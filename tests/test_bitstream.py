"""Metadata inside the encoded video: encoder strings, AVCHD camera records, MPEG user data - in every container."""
from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from app.containers import bitstream as BS
from app.core import engine
from app.core import models as M
from app.core.models import EDIT, REMOVE, Operation
from app.core.output import OutputOptions
from app.inspectors import exiftool, ffprobe
from app.presets.manager import BUILTINS, plan
from tests import fixture_factory as F
from tests import fixture_factory2 as F2
from tests.conftest import sha

PRESET = {p.name: p for p in BUILTINS}
USER_TEXT = b"MetaForgeTest Encoder 1.0 licensed to Jane Doe"
MDPM = "MDPM\x02\x18\x20\x20\x24\x05\x19\x17\x13\x45\x30"            # recorded 2024-05-17 13:45:30


def run(path, ops, **kw) -> M.ProcessReport:
    return engine.process_file(str(path), ops, OutputOptions(**kw))


def ok(r: M.ProcessReport) -> M.ProcessReport:
    assert r.status == M.S_SUCCESS, (r.status, r.errors, [c for c in r.checks if c["ok"] is False],
                                     [(x.name, x.status, x.message) for x in r.results
                                      if x.status in (M.V_FAILED, M.V_UNEXPECTED)])
    return r


def fields(path) -> dict[str, M.MetaField]:
    return engine.inspect_file(str(path), use_cache=False).field_map()


def contains(path, needle: bytes) -> bool:
    return needle in Path(path).read_bytes()


def with_user_data(es: bytes) -> bytes:
    """Insert an MPEG user-data block in front of every group of pictures of an MPEG-2 elementary stream."""
    block = BS.USER_DATA + USER_TEXT
    parts = es.split(b"\x00\x00\x01\xb8")
    assert len(parts) > 1, "no group-of-pictures header found"
    return (block + b"\x00\x00\x01\xb8").join(parts)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("bitstream")
    out = {ext: F2.make_container(d / f"clip{ext}") for ext in (".mkv", ".avi", ".m2ts")}
    x264 = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-g", "25", "-c:a", "aac"]
    F2.ff([*F2.SRC, *x264, "-ar", "44100", str(d / "h264.flv")])
    out["flv"] = d / "h264.flv"
    camera = [*F2.SRC, *x264[:-2], "-bsf:v", "h264_metadata=sei_user_data=17ee8c60f84d11d98cd60800200c9a66+" + MDPM]
    F2.ff([*camera, "-c:a", "ac3", "-f", "mpegts", "-mpegts_m2ts_mode", "1", str(d / "camera.m2ts")])
    F2.ff([*camera, "-c:a", "aac", str(d / "camera.mp4")])
    F2.ff([*camera, "-c:a", "aac", str(d / "camera.mkv")])
    out.update(cam_m2ts=d / "camera.m2ts", cam_mp4=d / "camera.mp4", cam_mkv=d / "camera.mkv")
    # MPEG-2 video with user data, as a raw stream and inside the stream-oriented containers
    plain = d / "plain.m2v"
    F2.ff(["-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=2", "-c:v", "mpeg2video", "-g", "12",
           "-flags", "+bitexact", "-f", "mpeg2video", str(plain)])
    raw = d / "video.m2v"
    raw.write_bytes(with_user_data(plain.read_bytes()))
    audio = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2"]
    for key, name, extra in (("mpg", "movie.mpg", ["-c:a", "mp2", "-f", "vob"]), ("ts", "movie.ts", ["-c:a", "mp2"]),
                             ("mxf", "movie.mxf", ["-c:a", "pcm_s16le", "-ar", "48000"]),
                             ("m2mkv", "movie.mkv", ["-c:a", "mp2"])):
        F2.ff(["-fflags", "+genpts", "-f", "mpegvideo", "-r", "25", "-i", str(raw), *audio, "-map", "0:v", "-map", "1:a", "-c:v", "copy",
               *extra, str(d / name)])
        out[key] = d / name
    out["m2v"] = raw
    return out


@pytest.fixture()
def take(media, tmp_path):
    def _copy(key: str) -> Path:
        dst = tmp_path / media[key].name
        shutil.copyfile(media[key], dst)
        return dst
    return _copy


def mkv_cluster_crcs(path: Path) -> list[tuple[int, bytes, bytes]]:
    """(offset of the stored value, stored CRC-32, CRC-32 computed here) for every cluster that has one."""
    import zlib
    from app.containers import matroska as K
    data = path.read_bytes()
    out = []
    for start, end in K.MkvFile(str(path)).cluster_ranges():
        _eid, n = K.read_id(data, start)
        _size, m = K.read_size(data, start + n)
        body = start + n + m
        if data[body] == 0xBF and data[body + 1] == 0x84:
            out.append((body + 2, data[body + 2:body + 6], (zlib.crc32(data[body + 6:end]) & 0xFFFFFFFF).to_bytes(4, "little")))
    return out


def common_checks(src, r, needle: bytes) -> None:
    assert r.media_verdict == M.M_DECODED_IDENTICAL and not contains(r.output, needle)
    assert Path(r.output).stat().st_size == src.stat().st_size
    assert r.hashes["decoded_video_before"] == r.hashes["decoded_video_after"]
    payload = [c for c in r.checks if "payload SHA-256" in c["name"]]
    assert payload and payload[0]["ok"] and "overwritten" in payload[0]["name"]
    good, err = ffprobe.decode_check(r.output)
    assert good, err
    a, b = ffprobe.stream_hashes(str(src)), ffprobe.stream_hashes(r.output)
    if a is not None:                   # a raw stream without timestamps cannot be packet-hashed by FFmpeg
        assert {k: v for k, v in a.items() if not k.endswith(":v")} == {k: v for k, v in b.items() if not k.endswith(":v")}
    # the two files differ in the overwritten bytes only: same length, and every difference lies in the payload
    x, y = src.read_bytes(), Path(r.output).read_bytes()
    diff = [i for i in range(len(x)) if x[i] != y[i]]
    checksums = set()
    if src.suffix == ".mkv":
        # Matroska clusters carry a CRC-32 of their content: it must have been recalculated, and be right
        assert any("checksum" in n for n in r.notes)
        for at, stored, computed in mkv_cluster_crcs(Path(r.output)):
            assert stored == computed, "cluster checksum does not match its content"
            checksums |= set(range(at, at + 4))
        assert checksums and any(i in checksums for i in diff)
    assert diff and all(i in checksums or y[i] in (BS.FILL_TEXT, BS.FILL_BINARY) or 32 <= y[i] < 127 for i in diff)


@pytest.mark.parametrize("key", [".mkv", ".avi", ".m2ts", "flv"])
def test_encoder_settings_inside_h264_in_containers(take, key):
    src = take(key)
    h = sha(src)
    f = fields(src)["bs:/x264"]
    assert f.stream_level and f.value.startswith("x264 - core") and f.group == "Bitstream"
    insp = engine.inspect_file(str(src))
    assert not [o for o in plan(PRESET["Full Deep Clean"], insp) if o.field_id.startswith("bs:/")]
    refused = run(src, [Operation(REMOVE, f.id)])
    assert refused.status == M.S_FAILED and "explicit" in refused.errors[0]
    r = ok(run(src, [Operation(REMOVE, f.id, explicit=True)]))
    common_checks(src, r, b"x264 - core")
    assert "bs:/x264" not in fields(r.output)
    e = ok(run(src, [Operation(EDIT, f.id, "an encoder", explicit=True)], suffix="_e"))
    assert fields(e.output)["bs:/x264"].value.strip() == "an encoder" and not contains(e.output, b"x264 - core")
    long = run(src, [Operation(EDIT, f.id, "x" * 5000, explicit=True)], suffix="_l")
    assert long.status != M.S_SUCCESS and not contains(long.output or src, b"xxxxxxxxxxxx")
    assert sha(src) == h


@pytest.mark.parametrize("key", ["cam_m2ts", "cam_mp4", "cam_mkv"])
def test_avchd_camera_record_is_found_and_blanked(take, key):
    src = take(key)
    f = fields(src)["bs:/mdpm"]
    assert "recorded 2024-05-17 13:45:30" in f.value and f.category == "timestamp" and f.stream_level
    assert not f.editable and "occurrence" in f.location and int(f.location.split(", ")[1].split(" ")[0]) >= 2
    r = ok(run(src, [Operation(REMOVE, f.id, explicit=True)]))
    common_checks(src, r, b"MDPM")
    assert "bs:/mdpm" not in fields(r.output)
    after = exiftool.read_tags(r.output)
    assert not [k for k, v in after.items() if "2024:05:17" in str(v)], "ExifTool still reads the recording date"


@pytest.mark.parametrize("key", ["m2v", "mpg", "ts", "mxf", "m2mkv"])
def test_mpeg2_user_data_in_every_container(take, key):
    src = take(key)
    insp = engine.inspect_file(str(src))
    f = insp.field_map()["bs:/userdata"]
    assert f.value == USER_TEXT.decode() and f.stream_level and f.editable
    assert int(f.location.split(", ")[1].split(" ")[0]) >= 3            # one per group of pictures
    if key == "mpg":
        assert "native" in insp.adapter.lower() and insp.field_map()["ps:/format"].protected
        assert any("video stream 0" in x.value for x in insp.fields) and any("MPEG audio" in x.value for x in insp.fields)
    assert run(src, [Operation(REMOVE, f.id)]).status == M.S_FAILED
    r = ok(run(src, [Operation(REMOVE, f.id, explicit=True)]))
    common_checks(src, r, b"Jane Doe")
    assert "bs:/userdata" not in fields(r.output) and r.strategy != M.STRAT_REMUX
    e = ok(run(src, [Operation(EDIT, f.id, "Some Encoder", explicit=True)], suffix="_e"))
    assert fields(e.output)["bs:/userdata"].value.strip() == "Some Encoder" and not contains(e.output, b"Jane Doe")


# ------------------------------------------------------------------------------ packet boundaries
def ts_stream(es: bytes, sizes: list[int], pid: int = 0x100, other_every: int = 2) -> bytes:
    """Transport packets carrying one PES packet with `es`; `sizes` gives the payload bytes of the first packets
    (stuffed with an adaptation field), the rest use full packets. Packets of another PID are interleaved."""
    pes = b"\x00\x00\x01\xe0\x00\x00\x80\x00\x00" + es
    out, pos, cc, first = bytearray(), 0, 0, True
    sizes = list(sizes)
    n = 0
    while pos < len(pes):
        want = min(sizes.pop(0) if sizes else 184, 184, len(pes) - pos)
        head = bytearray([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10 | cc])
        if want < 184:
            fill = 184 - want
            head[3] |= 0x20
            head += bytes([fill - 1]) + (b"\x00" + b"\xff" * (fill - 2) if fill > 1 else b"")
        out += head + pes[pos:pos + want]
        assert len(out) % 188 == 0
        pos += want
        cc = (cc + 1) & 15
        first = False
        n += 1
        if n % other_every == 0:
            out += bytes([0x47, 0x00, 0x21, 0x10]) + b"\xab" * 184          # unrelated packet in between
    return bytes(out) + (bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184) * 3


def test_payloads_cut_by_transport_packets(tmp_path):
    text = b"camera text that must disappear " * 4
    sei = b"\x00\x00\x00\x01\x06\x05" + bytes([16 + len(text)]) + BS.UUID_X264 + text + b"\x80"
    user = BS.USER_DATA + USER_TEXT
    es = (b"\x00\x00\x01\xb3\x0a\x00\x78\x13\xff\xff\xe0\x18" + user + b"\x00\x00\x01\xb8\x00\x08\x00\x40"
          + b"\x00\x00\x01\x00\x00\x0f\xff\xf8" + sei + b"\x00\x00\x00\x01\x65" + bytes(range(1, 200)) * 3)
    header = 9
    uuid_at = header + es.index(BS.UUID_X264)
    code_at = header + es.index(user)
    for label, sizes in (("uuid split after 5 bytes", [code_at + 2, uuid_at + 5 - code_at - 2, 40]),
                         ("uuid split after 11 bytes", [uuid_at + 11, 30]),
                         ("start code split 1+3", [code_at + 1, 50]),
                         ("start code split 3+1, text cut twice", [code_at + 3, 20, 9, 60]),
                         ("no split", [184])):
        path = tmp_path / "split.ts"
        data = ts_stream(es, sizes)
        path.write_bytes(data)

        def make(mm):
            return BS.TsSegmenter(mm, 188, 0)
        ranges = [(0, len(data))]
        assert BS.has_mpeg_video(str(path), ranges, make), label
        found = {f.key: f for f in BS.scan(str(path), ranges, make, mpeg2=True)}
        assert set(found) == {"x264", "userdata"}, (label, list(found))
        assert found["x264"].value == text.decode() and found["userdata"].value == USER_TEXT.decode(), label
        undo = BS.overwrite(str(path), found["x264"], ranges, make) + BS.overwrite(str(path), found["userdata"], ranges, make)
        new = path.read_bytes()
        assert len(new) == len(data) and text[:12] not in new and b"Jane Doe" not in new, label
        changed = [i for i in range(len(data)) if data[i] != new[i]]
        covered = {o + k for o, d in undo for k in range(len(d))}
        assert set(changed) <= covered and len(covered) == len(text) + len(USER_TEXT), label
        assert len(changed) == len(text.replace(b" ", b"")) + len(USER_TEXT.replace(b" ", b"")), label
        # no packet header, adaptation field or foreign packet was touched: put the bytes back and compare
        BS.swap(str(path), undo)
        assert path.read_bytes() == data, label
        assert BS.scan(str(path), ranges, make, mpeg2=True) and not BS.scan(str(tmp_path / "split.ts"), [(0, 0)], make)


def test_escaped_bytes_and_captions_are_respected(tmp_path):
    # a camera record with zero bytes: the encoder had to insert emulation-prevention bytes (00 00 03)
    record = b"MDPM\x02\x18\x20\x20\x24\x05\x19\x17\x00\x00\x30"
    escaped = record.replace(b"\x00\x00\x30", b"\x00\x00\x03\x30")          # as stored in the stream
    sei = b"\x00\x00\x00\x01\x06\x05" + bytes([16 + len(record)]) + BS.UUID_MDPM + escaped + b"\x80"
    captions = BS.USER_DATA + b"GA94\x03\x41\xff\xfc\x94\x2c"
    es = (b"\x00\x00\x01\xb3\x0a\x00\x78\x13\xff\xff\xe0\x18" + captions + b"\x00\x00\x01\xb8\x00\x08\x00\x40" + sei
          + b"\x00\x00\x00\x01\x65" + bytes(range(1, 250)))
    path = tmp_path / "raw.bin"
    path.write_bytes(es)
    ranges = [(0, len(es))]
    found = {f.key: f for f in BS.scan(str(path), ranges, mpeg2=True)}
    assert set(found) == {"mdpm", "captions"} and found["captions"].protected
    assert "recorded 2024-05-17 00:00:30" in found["mdpm"].value
    with pytest.raises(M.UnsupportedOperation):
        BS.overwrite(str(path), found["captions"], ranges)
    undo = BS.overwrite(str(path), found["mdpm"], ranges)
    new = path.read_bytes()
    at = es.index(BS.UUID_MDPM) + 16
    assert new[at:at + len(escaped)] == bytes(c if c in (0, 3) and i >= len(escaped) - 4 else 0xFF
                                               for i, c in enumerate(escaped))
    assert new[:at] == es[:at] and new[at + len(escaped):] == es[at + len(escaped):] and captions in new
    assert sum(len(d) for _o, d in undo) == len(record) - 2 and not BS.scan(str(path), ranges)


def test_program_stream_index(media):
    idx = BS.PsIndex(str(media["mpg"]))
    assert idx.packs > 5 and idx.mpeg2 and idx.payloads and idx.end == idx.size
    kinds = {sid for sid, _sub in idx.streams}
    assert 0xE0 in kinds and 0xC0 in kinds
    total = sum(e - s for s, e, _sid in idx.payloads)
    assert total == idx.streams[(0xE0, None)].bytes
    with pytest.raises(M.MalformedFile):
        BS.PsIndex(str(media[".mkv"]))

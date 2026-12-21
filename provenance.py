"""Local source archives, signed generation records, and perceptual source lookup.

Records attest to a signing key's statement about stored bytes.  They are not
author certificates, trusted timestamps, or proof that visually similar media
was created by that key's holder.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import stat
import tempfile
import uuid

import numpy as np
from PIL import Image, ImageOps

try:
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
except ImportError:
    serialization = Ed25519PrivateKey = Ed25519PublicKey = None
    InvalidSignature = UnsupportedAlgorithm = ValueError


SCHEMA = "watermaker.provenance.v1"
SIGNING_DOMAIN = b"Watermaker provenance v1\x00"
FINGERPRINT_ALGORITHM = "watermaker-perceptual-v1"
MAX_RECORD_BYTES = 4 * 1024 * 1024
MAX_VIDEO_SAMPLES = 12
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_HASH64 = re.compile(r"[0-9a-f]{16}\Z")
_DCT = (np.cos(np.pi * (2 * np.arange(32) + 1)[None, :]
               * np.arange(32)[:, None] / 64) * math.sqrt(2 / 32))
_DCT[0] /= math.sqrt(2)


def _canonical(value: dict) -> bytes:
    # This is this tool's versioned serialization contract, not RFC 8785/JCS.
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    count = 0
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("媒体和归档对象必须是普通文件")
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            count += len(chunk)
    return digest.hexdigest(), count


def _commit_new(temporary: Path, destination: Path) -> None:
    """Publish complete bytes without replacing an existing archive entry."""
    try:
        os.link(temporary, destination)
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM, errno.ENOSYS):
            raise
        with destination.open("xb") as target:
            os.chmod(destination, 0o600)
            try:
                with temporary.open("rb") as source:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            except BaseException:
                destination.unlink(missing_ok=True)
                raise


def _write_new(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".provenance-", delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _commit_new(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _object_path(archive_dir: Path, digest: str) -> Path:
    if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise ValueError("来源档案中的 SHA-256 格式无效")
    return archive_dir / "objects" / digest


def stage_source(source: Path | bytes, archive_dir: Path) -> dict:
    """Copy a source into the content-addressed archive before decoding it."""
    archive_dir = Path(archive_dir).expanduser().resolve()
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    objects = archive_dir / "objects"
    if objects.is_symlink():
        raise ValueError("来源档案对象目录不能是符号链接")
    objects.mkdir(exist_ok=True, mode=0o700)
    digest = hashlib.sha256()
    size = 0
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=objects, prefix=".source-", delete=False) as handle:
            temporary = Path(handle.name)
            os.chmod(temporary, 0o600)
            if isinstance(source, (bytes, bytearray, memoryview)):
                incoming = io.BytesIO(source)
            else:
                incoming = os.fdopen(os.open(Path(source), os.O_RDONLY | os.O_NONBLOCK), "rb")
            with incoming:
                if not isinstance(source, (bytes, bytearray, memoryview)) and not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                    raise ValueError("原始媒体必须是普通文件")
                for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                    handle.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        hexdigest = digest.hexdigest()
        destination = _object_path(archive_dir, hexdigest)
        try:
            _commit_new(temporary, destination)
        except FileExistsError:
            # Existing blobs are never overwritten, including corrupted blobs.
            if destination.is_symlink() or _file_digest(destination) != (hexdigest, size):
                raise ValueError(f"已有来源档案对象损坏，未覆盖：{destination}")
        return {"path": str(destination), "sha256": hexdigest, "size": size}
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _keypair(key_file: Path):
    if Ed25519PrivateKey is None:
        raise ValueError("缺少数字签名依赖 cryptography，请先运行 bash watermaker.sh")
    key_file = Path(key_file).expanduser().absolute()
    if key_file.is_symlink():
        raise ValueError("签名私钥路径不能是符号链接")
    key_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    public_file = key_file.with_name(key_file.stem + ".pub.pem")
    lock_path = key_file.with_name(key_file.name + ".lock")
    if lock_path.is_symlink():
        raise ValueError("签名锁文件不能是符号链接")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if key_file.exists():
            if not key_file.is_file() or key_file.stat().st_size > 16384:
                raise ValueError("签名私钥必须是有效的小型 PEM 文件")
            try:
                key = serialization.load_pem_private_key(key_file.read_bytes(), password=None)
            except (ValueError, TypeError, UnsupportedAlgorithm) as error:
                raise ValueError("现有签名私钥无效或已加密；不会自动替换历史身份密钥") from error
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError("签名私钥必须为 Ed25519 PEM，不会自动替换历史身份密钥")
            os.chmod(key_file, 0o600)
        else:
            if public_file.exists():
                raise ValueError("已有身份公钥但缺少私钥；不会生成不同的密钥替换历史身份")
            key = Ed25519PrivateKey.generate()
            private_bytes = key.private_bytes(serialization.Encoding.PEM,
                                             serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption())
            _write_new(key_file, private_bytes)
        public = key.public_key()
        public_bytes = public.public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)
        if public_file.exists():
            if not public_file.is_file() or public_file.stat().st_size > 16384:
                raise ValueError("身份公钥必须是有效的小型 PEM 文件")
            try:
                known_public = serialization.load_pem_public_key(public_file.read_bytes())
                known_raw = known_public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            except (ValueError, TypeError, UnsupportedAlgorithm) as error:
                raise ValueError("现有公钥文件无效，未覆盖受信任公钥") from error
            raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            if not isinstance(known_public, Ed25519PublicKey) or known_raw != raw:
                raise ValueError("公钥与签名私钥不匹配，未覆盖受信任公钥")
        else:
            _write_new(public_file, public_bytes)
        return key, public_file


def _image_views(image: Image.Image) -> list[dict]:
    normalized = ImageOps.exif_transpose(image)
    if "A" in normalized.getbands() or "transparency" in normalized.info:
        rgba = normalized.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
    else:
        rgb = normalized.convert("RGB")
    width, height = rgb.size
    regions = [("full", (0, 0, width, height))]
    if width >= 16 and height >= 16:
        crop_width, crop_height = max(1, round(width * 0.8)), max(1, round(height * 0.8))
        regions.extend((name, (x, y, x + crop_width, y + crop_height)) for name, x, y in (
            ("center", (width - crop_width) // 2, (height - crop_height) // 2),
            ("top_left", 0, 0), ("top_right", width - crop_width, 0),
            ("bottom_left", 0, height - crop_height),
            ("bottom_right", width - crop_width, height - crop_height),
        ))
    views = []
    for name, box in regions:
        crop = rgb.crop(box)
        gray = np.asarray(crop.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
        frequency = (_DCT @ gray @ _DCT.T)[:8, :8].ravel()
        frequency[np.abs(frequency) < 1e-8] = 0
        bits = frequency > np.median(frequency[1:])
        bits[0] = False
        differences = np.asarray(crop.convert("L").resize((9, 8), Image.Resampling.LANCZOS))
        difference_bits = differences[:, 1:] > differences[:, :-1]
        mean = np.asarray(crop.resize((16, 16), Image.Resampling.BOX), dtype=np.float64).mean(axis=(0, 1))
        views.append({"region": name, "phash": np.packbits(bits).tobytes().hex(),
                      "dhash": np.packbits(difference_bits).tobytes().hex(),
                      "color": [round(float(value), 4) for value in mean],
                      "texture": round(float(gray.std()), 4)})
    return views


def _fingerprint(path: Path, media_kind: str | None = None) -> dict:
    if media_kind != "video":
        try:
            with Image.open(path) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise ValueError("来源指纹仅支持静态单帧图片")
                normalized = ImageOps.exif_transpose(image)
                return {"algorithm": FINGERPRINT_ALGORITHM, "kind": "image",
                        "width": normalized.width, "height": normalized.height,
                        "samples": [{"time": None, "views": _image_views(normalized)}]}
        except (OSError, ValueError):
            if media_kind == "image":
                raise ValueError("无法读取图片来源指纹")
    try:
        import av
    except ImportError as error:
        raise ValueError("缺少视频指纹依赖 PyAV，请先运行 bash watermaker.sh") from error
    try:
        with av.open(str(path)) as container:
            if len(container.streams.video) != 1:
                raise ValueError("视频来源指纹仅支持单视频轨")
            stream = container.streams.video[0]
            first = next(container.decode(video=0), None)
            if first is None:
                raise ValueError("视频没有可读取画面")
            rotation = first.rotation % 360
            if rotation % 90:
                raise ValueError("视频指纹暂不支持非直角显示旋转")
            width, height = (first.height, first.width) if rotation in (90, 270) else (first.width, first.height)
            start = float(stream.start_time * stream.time_base) if stream.start_time is not None else 0.0
            duration = float(stream.duration * stream.time_base) if stream.duration else None
            if not duration and container.duration:
                duration = container.duration / av.time_base
            samples = []
            times_seen = set()
            if duration and duration > 0:
                for fraction in np.linspace(0, 0.95, MAX_VIDEO_SAMPLES):
                    target = start + float(fraction) * duration
                    container.seek(round(target * av.time_base), backward=True, any_frame=False)
                    chosen = None
                    for frame in container.decode(video=0):
                        if frame.pts is None or frame.time_base is None:
                            continue
                        if float(frame.pts * frame.time_base) + 1e-6 >= target:
                            chosen = frame
                            break
                    if chosen is None:
                        continue
                    timestamp = float(chosen.pts * chosen.time_base)
                    if timestamp in times_seen:
                        continue
                    times_seen.add(timestamp)
                    image = chosen.to_image()
                    if rotation:
                        image = image.rotate(rotation, expand=True)
                    samples.append({"time": round(timestamp - start, 6), "views": _image_views(image)})
            else:
                # With no duration, bounded deterministic reservoir sampling keeps
                # memory independent of the number of decoded frames.
                container.seek(0, backward=True)
                rng = random.Random(0)
                count = 0
                for frame in container.decode(video=0):
                    count += 1
                    slot = count - 1 if count <= MAX_VIDEO_SAMPLES else rng.randrange(count)
                    if slot >= MAX_VIDEO_SAMPLES:
                        continue
                    image = frame.to_image()
                    if rotation:
                        image = image.rotate(rotation, expand=True)
                    timestamp = float(frame.pts * frame.time_base) - start if frame.pts is not None else 0.0
                    sample = {"time": round(timestamp, 6), "views": _image_views(image)}
                    if count <= MAX_VIDEO_SAMPLES:
                        samples.append(sample)
                    else:
                        samples[slot] = sample
                samples.sort(key=lambda sample: sample["time"])
            if not samples:
                image = first.to_image()
                if rotation:
                    image = image.rotate(rotation, expand=True)
                samples = [{"time": 0.0, "views": _image_views(image)}]
            return {"algorithm": FINGERPRINT_ALGORITHM, "kind": "video", "width": width,
                    "height": height, "duration": duration, "samples": samples}
    except av.error.FFmpegError as error:
        raise ValueError(f"无法读取媒体来源指纹：{error}") from error


def create_record(archive_dir: Path, key_file: Path, source: dict, encoded_path: Path, *,
                  source_name: str, output_name: str, media_kind: str,
                  trace_id: str | None, settings: dict) -> dict:
    """Archive generation inputs and outputs, then sign a standalone record."""
    archive_dir = Path(archive_dir).expanduser().resolve()
    source_path = _object_path(archive_dir, source.get("sha256"))
    if Path(source.get("path", "")).resolve() != source_path.resolve() or source_path.is_symlink():
        raise ValueError("来源快照路径与内容摘要不匹配")
    if _file_digest(source_path) != (source["sha256"], source["size"]):
        raise ValueError("原始来源快照已被修改，未签署凭证")
    if media_kind not in ("image", "video"):
        raise ValueError("来源档案类型必须为 image 或 video")
    output = stage_source(Path(encoded_path), archive_dir)
    source_fingerprint = _fingerprint(source_path, media_kind)
    output_fingerprint = _fingerprint(Path(output["path"]), media_kind)
    private_key, public_file = _keypair(Path(key_file))
    public_raw = private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_id = hashlib.sha256(public_raw).hexdigest()
    record_id = str(uuid.uuid4())
    record = {"record_id": record_id, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "time_source": "local_system_clock", "event": "generated", "signer_key_id": key_id,
              "source_name": str(source_name), "output_name": str(output_name), "media_kind": media_kind,
              "trace_id": trace_id, "settings": settings,
              "source": {"sha256": source["sha256"], "size": source["size"], "fingerprint": source_fingerprint},
              "output": {"sha256": output["sha256"], "size": output["size"], "fingerprint": output_fingerprint}}
    signed = {"schema": SCHEMA, "record": record}
    envelope = dict(signed, public_key=base64.b64encode(public_raw).decode("ascii"),
                    signature=base64.b64encode(private_key.sign(SIGNING_DOMAIN + _canonical(signed))).decode("ascii"))
    records = archive_dir / "records"
    if records.is_symlink():
        raise ValueError("来源凭证目录不能是符号链接")
    records.mkdir(exist_ok=True, mode=0o700)
    record_path = records / (record_id + ".json")
    _write_new(record_path, _canonical(envelope) + b"\n")
    return {"record_id": record_id, "record_path": str(record_path), "key_id": key_id,
            "public_key_path": str(public_file)}


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("凭证 JSON 含重复字段")
        result[key] = value
    return result


def _validate_fingerprint(value: dict) -> None:
    if not isinstance(value, dict) or value.get("algorithm") != FINGERPRINT_ALGORITHM:
        raise ValueError("凭证中的指纹版本不受支持")
    if value.get("kind") not in ("image", "video"):
        raise ValueError("凭证中的指纹媒体类型无效")
    for dimension in ("width", "height"):
        if type(value.get(dimension)) is not int or value[dimension] <= 0:
            raise ValueError("凭证中的媒体尺寸无效")
    samples = value.get("samples")
    if not isinstance(samples, list) or not 1 <= len(samples) <= MAX_VIDEO_SAMPLES:
        raise ValueError("凭证中的指纹采样数量无效")
    if value["kind"] == "image" and len(samples) != 1:
        raise ValueError("图片凭证不能包含多个时序采样")
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("凭证中的指纹采样无效")
        timestamp = sample.get("time")
        if timestamp is not None and (type(timestamp) not in (int, float) or not math.isfinite(timestamp)):
            raise ValueError("凭证中的采样时间无效")
        views = sample.get("views")
        if not isinstance(views, list) or not 1 <= len(views) <= 6:
            raise ValueError("凭证中的局部指纹数量无效")
        for view in views:
            if not isinstance(view, dict):
                raise ValueError("凭证中的局部指纹无效")
            for field in ("phash", "dhash"):
                if not isinstance(view.get(field), str) or _HASH64.fullmatch(view[field]) is None:
                    raise ValueError("凭证中的图像指纹格式无效")
            color = view.get("color")
            if (not isinstance(color, list) or len(color) != 3
                    or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 255 for v in color)):
                raise ValueError("凭证中的颜色指纹格式无效")
            texture = view.get("texture")
            if type(texture) not in (int, float) or not math.isfinite(texture) or texture < 0:
                raise ValueError("凭证中的纹理信息无效")


def _read_record(path: Path) -> tuple[dict, str]:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("来源凭证必须是普通文件")
            raw_document = handle.read(MAX_RECORD_BYTES + 1)
        if len(raw_document) > MAX_RECORD_BYTES:
            raise ValueError("凭证文件超过 4 MiB 限制")
        envelope = json.loads(raw_document.decode("utf-8"), object_pairs_hook=_unique_pairs,
                              parse_constant=lambda value: (_ for _ in ()).throw(ValueError("凭证含非有限数值")))
        if not isinstance(envelope, dict) or set(envelope) != {"schema", "record", "public_key", "signature"}:
            raise ValueError("凭证顶层结构无效")
        if envelope["schema"] != SCHEMA or not isinstance(envelope["record"], dict):
            raise ValueError("凭证版本或记录结构无效")
        raw = base64.b64decode(envelope["public_key"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        if len(raw) != 32 or len(signature) != 64:
            raise ValueError("凭证公钥或签名长度无效")
        key_id = hashlib.sha256(raw).hexdigest()
        record = envelope["record"]
        if record.get("signer_key_id") != key_id:
            raise ValueError("凭证签名者与公钥不匹配")
        signed = {"schema": SCHEMA, "record": record}
        Ed25519PublicKey.from_public_bytes(raw).verify(signature, SIGNING_DOMAIN + _canonical(signed))
        if not isinstance(record.get("record_id"), str) or str(uuid.UUID(record["record_id"])) != record["record_id"]:
            raise ValueError("凭证编号无效")
        if record.get("media_kind") not in ("image", "video"):
            raise ValueError("凭证媒体类型无效")
        if record.get("time_source") != "local_system_clock" or record.get("event") != "generated":
            raise ValueError("凭证时间或事件声明版本无效")
        if not isinstance(record.get("created_at"), str) or not isinstance(record.get("settings"), dict):
            raise ValueError("凭证记录字段无效")
        for label in ("source_name", "output_name"):
            if not isinstance(record.get(label), str):
                raise ValueError("凭证媒体名称无效")
        if record.get("trace_id") is not None and not isinstance(record["trace_id"], str):
            raise ValueError("凭证追踪标记无效")
        for role in ("source", "output"):
            media = record.get(role)
            if not isinstance(media, dict) or not isinstance(media.get("sha256"), str) or _SHA256.fullmatch(media["sha256"]) is None:
                raise ValueError("凭证媒体摘要格式无效")
            if type(media.get("size")) is not int or media["size"] < 0:
                raise ValueError("凭证媒体长度无效")
            _validate_fingerprint(media.get("fingerprint"))
            if media["fingerprint"]["kind"] != record["media_kind"]:
                raise ValueError("凭证媒体类型与指纹类型不匹配")
        return record, key_id
    except InvalidSignature as error:
        raise ValueError("数字签名无效，凭证可能被篡改") from error
    except (TypeError, KeyError, UnicodeError, RecursionError, UnsupportedAlgorithm) as error:
        raise ValueError("凭证格式或签名算法无效") from error


def _view_similarity(first: dict, second: dict) -> float | None:
    # Flat-color images have too little information for useful attribution.
    if first["texture"] < 4 or second["texture"] < 4:
        return None
    phash = (int(first["phash"], 16) ^ int(second["phash"], 16)).bit_count()
    dhash = (int(first["dhash"], 16) ^ int(second["dhash"], 16)).bit_count()
    color = math.sqrt(sum((a - b) ** 2 for a, b in zip(first["color"], second["color"])) / 3)
    if phash > 10 or dhash > 18 or color > 60:
        return None
    return 1 - (0.65 * phash + 0.35 * dhash) / 64


def _similarity(query: dict, stored: dict) -> tuple[float, int] | None:
    query_samples, stored_samples = query["samples"], stored["samples"]
    matches = []
    matched_indices = set()
    for query_index, query_sample in enumerate(query_samples):
        best = None
        for index, stored_sample in enumerate(stored_samples):
            for first in query_sample["views"]:
                for second in stored_sample["views"]:
                    score = _view_similarity(first, second)
                    if score is not None:
                        # Static footage can have identical hashes in every
                        # sampled frame.  Resolve ties by independent sample
                        # coverage, then relative time, rather than index zero.
                        distance = abs(query_index / max(1, len(query_samples) - 1)
                                       - index / max(1, len(stored_samples) - 1))
                        priority = (score, index not in matched_indices, -distance)
                        if best is None or priority > best[2]:
                            best = (score, index, priority)
        if best is not None:
            matches.append(best[0])
            matched_indices.add(best[1])
    if query["kind"] == "video" and stored["kind"] == "video":
        needed = min(3, len(query_samples))
        if len(matches) < needed or len(matches) / len(query_samples) < 0.4:
            return None
        if len(stored_samples) > 1 and len(matched_indices) < 2:
            return None
        return sum(matches) / len(matches), len(matches)
    if matches:
        return max(matches), len(matches)
    return None


def verify_source(query_path: Path, archive_dir: Path, *, trusted_key: Path | None = None,
                  proof_path: Path | None = None, search_only: bool = False) -> dict:
    """Verify exact bytes first; similarity is always a candidate, never proof."""
    if Ed25519PublicKey is None:
        raise ValueError("缺少数字签名依赖 cryptography，请先运行 bash watermaker.sh")
    query_path, archive_dir = Path(query_path).expanduser().resolve(), Path(archive_dir).expanduser().resolve()
    digest, size = _file_digest(query_path)
    result = {"status": "not_found", "query_sha256": digest, "query_size": size,
              "matches": [], "warnings": [], "timestamp_trusted": False,
              "authorship_verified": False}
    trusted_id = None
    if trusted_key is not None and Path(trusted_key).expanduser().exists():
        try:
            if not Path(trusted_key).expanduser().is_file() or Path(trusted_key).expanduser().stat().st_size > 16384:
                raise ValueError("受信任公钥必须是有效的小型 PEM 文件")
            key = serialization.load_pem_public_key(Path(trusted_key).expanduser().read_bytes())
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError("受信任公钥必须为 Ed25519 公钥")
            trusted_id = hashlib.sha256(key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()
        except (ValueError, TypeError, UnsupportedAlgorithm) as error:
            raise ValueError("无法加载独立受信任公钥") from error
    else:
        result["warnings"].append("未提供可用的独立受信公钥；凭证自带公钥不会自动获得信任")
    if proof_path is not None:
        paths = [Path(proof_path).expanduser().resolve()]
    else:
        records_dir = archive_dir / "records"
        paths = sorted(records_dir.glob("*.json")) if records_dir.is_dir() else []
    documents = []
    invalid_count = 0
    for path in paths:
        try:
            record, key_id = _read_record(path)
            documents.append((path, record, key_id, key_id == trusted_id))
        except (OSError, ValueError) as error:
            invalid_count += 1
            result["warnings"].append(f"无效凭证 {path.name}：{error}")
    integrity_cache = {}

    def integrity(record: dict) -> str:
        if proof_path is not None:
            available = all(_object_path(archive_dir, record[role]["sha256"]).is_file() for role in ("source", "output"))
            if not available:
                warning = "未提供完整来源归档对象；这里只核验凭证和查询文件，未核验完整来源链"
                if warning not in result["warnings"]:
                    result["warnings"].append(warning)
                return "unavailable"
        for role in ("source", "output"):
            media = record[role]
            expected = (media["sha256"], media["size"])
            blob = _object_path(archive_dir, media["sha256"])
            if expected not in integrity_cache:
                integrity_cache[expected] = (not blob.is_symlink() and blob.is_file() and _file_digest(blob) == expected)
            if not integrity_cache[expected]:
                raise ValueError(f"归档的 {role} 对象缺失或摘要不匹配")
        return "verified"

    exact = []
    unknown_exact = []
    for path, record, key_id, trusted in documents:
        roles = [role for role in ("source", "output")
                 if record[role]["sha256"] == digest and record[role]["size"] == size]
        if not roles:
            continue
        try:
            archived = integrity(record)
        except (OSError, ValueError) as error:
            invalid_count += 1
            result["warnings"].append(f"凭证 {path.name} 的归档验证失败：{error}")
            continue
        match = {"record_id": record["record_id"], "record_path": str(path), "key_id": key_id,
                 "signature_valid": True, "trusted_signer": trusted,
                 "match_type": "output_exact" if "output" in roles else "source_exact",
                 "matched_roles": roles, "score": 1.0, "archive_integrity": archived,
                 "source_name": record["source_name"], "output_name": record["output_name"],
                 "trace_id": record["trace_id"], "created_at": record["created_at"],
                 "time_source": record["time_source"]}
        (exact if trusted else unknown_exact).append(match)
    if exact:
        result.update(status="exact", matches=exact)
        return result
    if unknown_exact:
        result.update(status="untrusted", matches=unknown_exact)
        return result
    if not documents:
        if invalid_count:
            result["status"] = "invalid"
        return result
    query_fingerprint = _fingerprint(query_path)
    similar = []
    unknown_similar = []
    for path, record, key_id, trusted in documents:
        best = None
        for role in ("source", "output"):
            comparison = _similarity(query_fingerprint, record[role]["fingerprint"])
            if comparison is not None and (best is None or comparison[0] > best[0]):
                best = (comparison[0], comparison[1], role)
        if best is None:
            continue
        try:
            archived = integrity(record)
        except (OSError, ValueError) as error:
            invalid_count += 1
            result["warnings"].append(f"候选凭证 {path.name} 的归档验证失败：{error}")
            continue
        stored_kind = record[best[2]]["fingerprint"]["kind"]
        match_type = ("video_frame_similar" if query_fingerprint["kind"] != stored_kind
                      else "video_similar" if stored_kind == "video" else "image_similar")
        match = {"record_id": record["record_id"], "record_path": str(path), "key_id": key_id,
                 "signature_valid": True, "trusted_signer": trusted,
                 "match_type": match_type,
                 "score": round(best[0], 6), "matched_samples": best[1], "fingerprint_role": best[2],
                 "archive_integrity": archived, "source_name": record["source_name"],
                 "output_name": record["output_name"], "trace_id": record["trace_id"],
                 "created_at": record["created_at"], "time_source": record["time_source"]}
        (similar if trusted else unknown_similar).append(match)
    if similar:
        result.update(status="candidate", matches=sorted(similar, key=lambda item: item["score"], reverse=True)[:10])
    elif unknown_similar:
        result.update(status="untrusted", matches=sorted(unknown_similar, key=lambda item: item["score"], reverse=True)[:10])
    elif invalid_count:
        result["status"] = "invalid"
    if result["status"] == "candidate":
        result["warnings"].append("内容指纹仅为相似候选，不证明作者身份、同一文件或可信创作时间")
    return result

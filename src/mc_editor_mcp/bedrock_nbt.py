"""
Pure-Python Minecraft Bedrock Edition Little-Endian NBT Reader for level.dat.

Inspired by 8Crafter-Studios/Bedrock-World-Editor & w1zardz/bedrock-nbt-editor:
- Parses Bedrock level.dat 8-byte header (uint32 storage_version + uint32 payload_length)
- Decodes all 12 standard Little-Endian NBT tag types (TAG_End .. TAG_Long_Array)
- Extracts high-level map metadata (LevelName, SpawnX/Y/Z, GameType, Difficulty, RandomSeed,
  Generator, experiments, gamerules, InventoryVersion, etc.) with zero third-party deps.
"""

from __future__ import annotations

import io
import math
import struct
from pathlib import Path
from typing import Any

TAG_END = 0
TAG_BYTE = 1
TAG_SHORT = 2
TAG_INT = 3
TAG_LONG = 4
TAG_FLOAT = 5
TAG_DOUBLE = 6
TAG_BYTE_ARRAY = 7
TAG_STRING = 8
TAG_LIST = 9
TAG_COMPOUND = 10
TAG_INT_ARRAY = 11
TAG_LONG_ARRAY = 12


def _safe_json_float(val: float) -> float | str:
    if math.isnan(val):
        return "NaN"
    if math.isinf(val):
        return "Infinity" if val > 0 else "-Infinity"
    return val


class BedrockNBTError(ValueError):
    """Raised when a Bedrock NBT payload cannot be parsed."""


class _LENBTReader:
    def __init__(self, data: bytes):
        self.buf = io.BytesIO(data)
        self.length = len(data)

    def _read_exact(self, n: int) -> bytes:
        chunk = self.buf.read(n)
        if len(chunk) != n:
            raise BedrockNBTError(f"Unexpected EOF reading {n} byte(s) at offset {self.buf.tell()}")
        return chunk

    def read_u8(self) -> int:
        return struct.unpack("<B", self._read_exact(1))[0]

    def read_i8(self) -> int:
        return struct.unpack("<b", self._read_exact(1))[0]

    def read_i16(self) -> int:
        return struct.unpack("<h", self._read_exact(2))[0]

    def read_u16(self) -> int:
        return struct.unpack("<H", self._read_exact(2))[0]

    def read_i32(self) -> int:
        return struct.unpack("<i", self._read_exact(4))[0]

    def read_i64(self) -> int:
        return struct.unpack("<q", self._read_exact(8))[0]

    def read_f32(self) -> float:
        return struct.unpack("<f", self._read_exact(4))[0]

    def read_f64(self) -> float:
        return struct.unpack("<d", self._read_exact(8))[0]

    def read_str(self) -> str:
        n = self.read_u16()
        return self._read_exact(n).decode("utf-8", errors="replace")

    def read_payload(self, tag_type: int, depth: int = 0) -> Any:
        if depth > 64:
            raise BedrockNBTError("NBT nesting depth exceeded limit (64)")
        if tag_type == TAG_BYTE:
            return self.read_i8()
        if tag_type == TAG_SHORT:
            return self.read_i16()
        if tag_type == TAG_INT:
            return self.read_i32()
        if tag_type == TAG_LONG:
            return self.read_i64()
        if tag_type == TAG_FLOAT:
            return _safe_json_float(self.read_f32())
        if tag_type == TAG_DOUBLE:
            return _safe_json_float(self.read_f64())
        if tag_type == TAG_BYTE_ARRAY:
            count = self.read_i32()
            if count < 0 or count > 10_000_000:
                raise BedrockNBTError(f"Invalid TAG_Byte_Array length: {count}")
            raw = self._read_exact(count)
            return {"_nbt_type": "byte_array", "length": count, "preview_hex": raw[:32].hex()}
        if tag_type == TAG_STRING:
            return self.read_str()
        if tag_type == TAG_LIST:
            elem_type = self.read_u8()
            count = self.read_i32()
            if count < 0 or count > 1_000_000:
                raise BedrockNBTError(f"Invalid TAG_List length: {count}")
            return [self.read_payload(elem_type, depth + 1) for _ in range(count)]
        if tag_type == TAG_COMPOUND:
            out: dict[str, Any] = {}
            while True:
                t = self.read_u8()
                if t == TAG_END:
                    break
                name = self.read_str()
                out[name] = self.read_payload(t, depth + 1)
            return out
        if tag_type == TAG_INT_ARRAY:
            count = self.read_i32()
            if count < 0 or count > 1_000_000:
                raise BedrockNBTError(f"Invalid TAG_Int_Array length: {count}")
            return list(struct.unpack(f"<{count}i", self._read_exact(count * 4)))
        if tag_type == TAG_LONG_ARRAY:
            count = self.read_i32()
            if count < 0 or count > 1_000_000:
                raise BedrockNBTError(f"Invalid TAG_Long_Array length: {count}")
            return list(struct.unpack(f"<{count}q", self._read_exact(count * 8)))
        raise BedrockNBTError(f"Unknown NBT tag type: {tag_type}")

    def read_root(self) -> tuple[str, Any]:
        root_type = self.read_u8()
        if root_type != TAG_COMPOUND:
            raise BedrockNBTError(f"Expected root TAG_Compound (10), got {root_type}")
        root_name = self.read_str()
        return root_name, self.read_payload(TAG_COMPOUND, 0)


_GAMERULE_KEYS = (
    "commandsEnabled",
    "cheatsEnabled",
    "dodaylightcycle",
    "doweathercycle",
    "domobspawning",
    "domobloot",
    "doentitydrops",
    "dofiretick",
    "keepinventory",
    "mobgriefing",
    "pvp",
    "naturalregeneration",
    "randomtickspeed",
    "showcoordinates",
    "commandblocksenabled",
)


def read_bedrock_level_dat(level_dat_path: Path, include_all_tags: bool = False) -> dict[str, Any]:
    """Read and parse a Minecraft Bedrock Edition level.dat file."""
    if not level_dat_path.is_file():
        raise FileNotFoundError(f"level.dat not found: {level_dat_path}")
    raw = level_dat_path.read_bytes()
    if len(raw) < 12:
        raise BedrockNBTError(f"level.dat too small ({len(raw)} bytes)")

    storage_version, payload_len = struct.unpack("<II", raw[:8])
    payload = raw[8 : 8 + payload_len] if (8 + payload_len) <= len(raw) else raw[8:]

    reader = _LENBTReader(payload)
    root_name, data = reader.read_root()
    if not isinstance(data, dict):
        raise BedrockNBTError("Parsed level.dat root is not a Compound tag")

    summary = {
        "level_name": data.get("LevelName"),
        "storage_version": storage_version,
        "inventory_version": data.get("InventoryVersion"),
        "minimum_compatible_client_version": data.get("MinimumCompatibleClientVersion"),
        "game_type": data.get("GameType"),
        "difficulty": data.get("Difficulty"),
        "generator": data.get("Generator"),
        "random_seed": data.get("RandomSeed"),
        "spawn": [data.get("SpawnX"), data.get("SpawnY"), data.get("SpawnZ")],
        "limited_world_origin": [data.get("LimitedWorldOriginX"), data.get("LimitedWorldOriginY"), data.get("LimitedWorldOriginZ")],
        "time": data.get("Time"),
        "last_played": data.get("LastPlayed"),
        "experiments": data.get("experiments"),
        "gamerules": {k: data[k] for k in _GAMERULE_KEYS if k in data},
    }

    result: dict[str, Any] = {
        "ok": True,
        "file": str(level_dat_path),
        "root_name": root_name,
        "tag_count": len(data),
        "summary": summary,
    }
    if include_all_tags:
        result["all_tags"] = data
    return result

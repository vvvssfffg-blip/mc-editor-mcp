use std::path::Path;

use serde_json::{json, Map, Value};

use crate::util::json_f64;

const TAG_END: u8 = 0;
const TAG_BYTE: u8 = 1;
const TAG_SHORT: u8 = 2;
const TAG_INT: u8 = 3;
const TAG_LONG: u8 = 4;
const TAG_FLOAT: u8 = 5;
const TAG_DOUBLE: u8 = 6;
const TAG_BYTE_ARRAY: u8 = 7;
const TAG_STRING: u8 = 8;
const TAG_LIST: u8 = 9;
const TAG_COMPOUND: u8 = 10;
const TAG_INT_ARRAY: u8 = 11;
const TAG_LONG_ARRAY: u8 = 12;

const GAMERULE_KEYS: &[&str] = &[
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
];

struct LeNbtReader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> LeNbtReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    fn read_exact(&mut self, n: usize) -> Result<&'a [u8], String> {
        if self.pos.checked_add(n).map_or(true, |end| end > self.data.len()) {
            return Err(format!(
                "Unexpected EOF reading {n} byte(s) at offset {}",
                self.pos
            ));
        }
        let slice = &self.data[self.pos..self.pos + n];
        self.pos += n;
        Ok(slice)
    }

    fn read_u8(&mut self) -> Result<u8, String> {
        Ok(self.read_exact(1)?[0])
    }

    fn read_i8(&mut self) -> Result<i8, String> {
        Ok(self.read_exact(1)?[0] as i8)
    }

    fn read_i16(&mut self) -> Result<i16, String> {
        let b = self.read_exact(2)?;
        Ok(i16::from_le_bytes([b[0], b[1]]))
    }

    fn read_u16(&mut self) -> Result<u16, String> {
        let b = self.read_exact(2)?;
        Ok(u16::from_le_bytes([b[0], b[1]]))
    }

    fn read_i32(&mut self) -> Result<i32, String> {
        let b = self.read_exact(4)?;
        Ok(i32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }

    fn read_i64(&mut self) -> Result<i64, String> {
        let b = self.read_exact(8)?;
        Ok(i64::from_le_bytes([
            b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
        ]))
    }

    fn read_f32(&mut self) -> Result<f32, String> {
        let b = self.read_exact(4)?;
        Ok(f32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }

    fn read_f64(&mut self) -> Result<f64, String> {
        let b = self.read_exact(8)?;
        Ok(f64::from_le_bytes([
            b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
        ]))
    }

    fn read_str(&mut self) -> Result<String, String> {
        let n = self.read_u16()? as usize;
        let b = self.read_exact(n)?;
        Ok(String::from_utf8_lossy(b).into_owned())
    }

    fn read_payload(&mut self, tag_type: u8, depth: usize) -> Result<Value, String> {
        if depth > 64 {
            return Err("NBT nesting depth exceeded limit (64)".into());
        }
        match tag_type {
            TAG_BYTE => Ok(Value::from(self.read_i8()?)),
            TAG_SHORT => Ok(Value::from(self.read_i16()?)),
            TAG_INT => Ok(Value::from(self.read_i32()?)),
            TAG_LONG => Ok(Value::from(self.read_i64()?)),
            TAG_FLOAT => Ok(json_f64(self.read_f32()? as f64)),
            TAG_DOUBLE => Ok(json_f64(self.read_f64()?)),
            TAG_BYTE_ARRAY => {
                let count = self.read_i32()?;
                if !(0..=10_000_000).contains(&count) {
                    return Err(format!("Invalid TAG_Byte_Array length: {count}"));
                }
                let raw = self.read_exact(count as usize)?;
                let preview = hex::encode(&raw[..raw.len().min(32)]);
                Ok(json!({
                    "_nbt_type": "byte_array",
                    "length": count,
                    "preview_hex": preview,
                }))
            }
            TAG_STRING => Ok(Value::String(self.read_str()?)),
            TAG_LIST => {
                let elem_type = self.read_u8()?;
                let count = self.read_i32()?;
                if !(0..=1_000_000).contains(&count) {
                    return Err(format!("Invalid TAG_List length: {count}"));
                }
                let mut arr = Vec::with_capacity(count as usize);
                for _ in 0..count {
                    arr.push(self.read_payload(elem_type, depth + 1)?);
                }
                Ok(Value::Array(arr))
            }
            TAG_COMPOUND => {
                let mut map = Map::new();
                loop {
                    let t = self.read_u8()?;
                    if t == TAG_END {
                        break;
                    }
                    let name = self.read_str()?;
                    let val = self.read_payload(t, depth + 1)?;
                    map.insert(name, val);
                }
                Ok(Value::Object(map))
            }
            TAG_INT_ARRAY => {
                let count = self.read_i32()?;
                if !(0..=1_000_000).contains(&count) {
                    return Err(format!("Invalid TAG_Int_Array length: {count}"));
                }
                let mut arr = Vec::with_capacity(count as usize);
                for _ in 0..count {
                    arr.push(Value::from(self.read_i32()?));
                }
                Ok(Value::Array(arr))
            }
            TAG_LONG_ARRAY => {
                let count = self.read_i32()?;
                if !(0..=1_000_000).contains(&count) {
                    return Err(format!("Invalid TAG_Long_Array length: {count}"));
                }
                let mut arr = Vec::with_capacity(count as usize);
                for _ in 0..count {
                    arr.push(Value::from(self.read_i64()?));
                }
                Ok(Value::Array(arr))
            }
            other => Err(format!("Unknown NBT tag type: {other}")),
        }
    }

    fn read_root(&mut self) -> Result<(String, Map<String, Value>), String> {
        let root_type = self.read_u8()?;
        if root_type != TAG_COMPOUND {
            return Err(format!(
                "Expected root TAG_Compound (10), got {root_type}"
            ));
        }
        let root_name = self.read_str()?;
        match self.read_payload(TAG_COMPOUND, 0)? {
            Value::Object(map) => Ok((root_name, map)),
            _ => Err("Parsed level.dat root is not a Compound tag".into()),
        }
    }
}

pub fn read_bedrock_level_dat(level_dat_path: &Path, include_all_tags: bool) -> Result<Value, String> {
    if !level_dat_path.is_file() {
        return Err(format!("level.dat not found: {}", level_dat_path.display()));
    }
    let raw = std::fs::read(level_dat_path)
        .map_err(|e| format!("Failed reading {}: {e}", level_dat_path.display()))?;
    if raw.len() < 12 {
        return Err(format!("level.dat too small ({} bytes)", raw.len()));
    }

    let storage_version = u32::from_le_bytes([raw[0], raw[1], raw[2], raw[3]]);
    let payload_len = u32::from_le_bytes([raw[4], raw[5], raw[6], raw[7]]) as usize;
    let payload = if 8 + payload_len <= raw.len() {
        &raw[8..8 + payload_len]
    } else {
        &raw[8..]
    };

    let mut reader = LeNbtReader::new(payload);
    let (root_name, data) = reader.read_root()?;

    let mut gamerules = Map::new();
    for &k in GAMERULE_KEYS {
        if let Some(v) = data.get(k) {
            gamerules.insert(k.to_string(), v.clone());
        }
    }

    let get_or_null = |k: &str| data.get(k).cloned().unwrap_or(Value::Null);

    let summary = json!({
        "level_name": get_or_null("LevelName"),
        "storage_version": storage_version,
        "inventory_version": get_or_null("InventoryVersion"),
        "minimum_compatible_client_version": get_or_null("MinimumCompatibleClientVersion"),
        "game_type": get_or_null("GameType"),
        "difficulty": get_or_null("Difficulty"),
        "generator": get_or_null("Generator"),
        "random_seed": get_or_null("RandomSeed"),
        "spawn": [get_or_null("SpawnX"), get_or_null("SpawnY"), get_or_null("SpawnZ")],
        "limited_world_origin": [
            get_or_null("LimitedWorldOriginX"),
            get_or_null("LimitedWorldOriginY"),
            get_or_null("LimitedWorldOriginZ")
        ],
        "time": get_or_null("Time"),
        "last_played": get_or_null("LastPlayed"),
        "experiments": get_or_null("experiments"),
        "gamerules": Value::Object(gamerules),
    });

    let mut result = Map::new();
    result.insert("ok".into(), Value::Bool(true));
    result.insert("file".into(), Value::String(level_dat_path.to_string_lossy().into_owned()));
    result.insert("root_name".into(), Value::String(root_name));
    result.insert("tag_count".into(), Value::from(data.len()));
    result.insert("summary".into(), summary);
    if include_all_tags {
        result.insert("all_tags".into(), Value::Object(data));
    }
    Ok(Value::Object(result))
}

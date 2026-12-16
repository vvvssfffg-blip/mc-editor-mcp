# -*- coding: utf-8 -*-
"""
Bedrock 3D Entity Model & Texture Auditor for MC_MCP_Bridge (Python 3.6+ stdlib only).

Detects:
- Coplanar overlapping faces causing Z-fighting flicker (full bone + cube rotation transform)
- Duplicate / cloned 3D geometry silhouettes across models in the resource pack
- Box-UV overlaps, out-of-bounds UV coordinates, non-integer Box-UV cube sizes
- Texture PNG dimension mismatches (reads PNG IHDR directly, zero external deps)
- Ground clipping (min_y < -0.15)
- Missing geometry / texture references in client .entity.json files
"""

import hashlib
import json
import math
import os
import struct


def _read_png_dimensions(path):
    """Read (width, height) from PNG IHDR without Pillow."""
    try:
        with open(path, "rb") as f:
            hdr = f.read(24)
        if len(hdr) < 24 or hdr[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        w, h = struct.unpack(">II", hdr[16:24])
        return (int(w), int(h))
    except Exception:
        return None


def _rot_point(pt, pivot, rot_deg):
    if not rot_deg or not any(abs(float(a)) > 1e-5 for a in rot_deg):
        return pt
    x, y, z = pt[0] - pivot[0], pt[1] - pivot[1], pt[2] - pivot[2]
    rx = math.radians(float(rot_deg[0]))
    ry = math.radians(float(rot_deg[1]))
    rz = math.radians(float(rot_deg[2]))
    if abs(rx) > 1e-6:
        c, s = math.cos(rx), math.sin(rx)
        y, z = y * c + z * s, -y * s + z * c
    if abs(ry) > 1e-6:
        c, s = math.cos(ry), math.sin(ry)
        x, z = x * c + z * s, -x * s + z * c
    if abs(rz) > 1e-6:
        c, s = math.cos(rz), math.sin(rz)
        x, y = x * c - y * s, x * s + y * c
    return (x + pivot[0], y + pivot[1], z + pivot[2])


def _vsub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vcross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vdot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vnorm(a):
    m = math.sqrt(_vdot(a, a))
    if m < 1e-9:
        return (0.0, 0.0, 0.0)
    return (a[0] / m, a[1] / m, a[2] / m)


def _quads_coplanar_overlap(q1, q2, eps_plane=0.035, eps_ov=0.008):
    _, pts1, n1, bb1 = q1
    _, pts2, n2, bb2 = q2
    if (bb1[1] + eps_plane < bb2[0] or bb2[1] + eps_plane < bb1[0] or
            bb1[3] + eps_plane < bb2[2] or bb2[3] + eps_plane < bb1[2] or
            bb1[5] + eps_plane < bb2[4] or bb2[5] + eps_plane < bb1[4]):
        return False
    if _vdot(n1, n2) < 0.994:
        return False
    if abs(_vdot(n1, _vsub(pts2[0], pts1[0]))) >= eps_plane:
        return False
    u = _vnorm(_vsub(pts1[1], pts1[0]))
    v = _vnorm(_vcross(n1, u))
    if _vdot(u, u) < 0.5 or _vdot(v, v) < 0.5:
        return False
    p0 = pts1[0]
    u1 = [_vdot(_vsub(p, p0), u) for p in pts1]
    v1 = [_vdot(_vsub(p, p0), v) for p in pts1]
    u2 = [_vdot(_vsub(p, p0), u) for p in pts2]
    v2 = [_vdot(_vsub(p, p0), v) for p in pts2]
    ovu = min(max(u1), max(u2)) - max(min(u1), min(u2))
    ovv = min(max(v1), max(v2)) - max(min(v1), min(v2))
    return ovu > eps_ov and ovv > eps_ov


def _extract_geometries(data):
    """Support both Bedrock 1.12+ minecraft:geometry[] and legacy 1.8 geometry.* dicts."""
    out = []
    if isinstance(data, dict) and isinstance(data.get("minecraft:geometry"), list):
        for g in data["minecraft:geometry"]:
            if not isinstance(g, dict):
                continue
            desc = g.get("description") or {}
            gid = str(desc.get("identifier") or "")
            tw = int(desc.get("texture_width") or 64)
            th = int(desc.get("texture_height") or 64)
            bones = g.get("bones") or []
            out.append((gid, tw, th, bones))
    elif isinstance(data, dict):
        for k, v in data.items():
            if str(k).startswith("geometry.") and isinstance(v, dict):
                gid = str(k).split(":", 1)[0]
                tw = int(v.get("texturewidth") or 64)
                th = int(v.get("textureheight") or 64)
                bones = v.get("bones") or []
                out.append((gid, tw, th, bones))
    return out


def audit_single_geometry(gid, tex_w, tex_h, bones, eps_plane=0.035):
    """Audit one Bedrock geometry for Z-fighting, UV issues, ground clipping, and fingerprint."""
    bone_map = {str(b.get("name") or ""): b for b in bones if isinstance(b, dict)}
    cube_quads = []
    uv_oob = []
    uv_overlaps = []
    non_int_sizes = []
    min_y = None
    fp_sig = []

    # Pixel occupancy grid for Box-UV overlap check (capped to <=1024x1024 for memory safety)
    check_uv_grid = (1 <= tex_w <= 1024 and 1 <= tex_h <= 1024)
    uv_owner = {} if check_uv_grid else None

    def transform_chain(pt, bname):
        cur = bname
        p = pt
        seen = set()
        while cur and cur in bone_map and cur not in seen:
            seen.add(cur)
            b = bone_map[cur]
            if b.get("rotation"):
                p = _rot_point(p, b.get("pivot") or [0, 0, 0], b["rotation"])
            cur = b.get("parent")
        return p

    cube_idx = 0
    for b in bones:
        if not isinstance(b, dict):
            continue
        bname = str(b.get("name") or "")
        cubes_fp = []
        for c in b.get("cubes") or []:
            if not isinstance(c, dict):
                continue
            org = c.get("origin") or [0, 0, 0]
            sz = c.get("size") or [0, 0, 0]
            if len(org) < 3 or len(sz) < 3:
                continue
            ox, oy, oz = float(org[0]), float(org[1]), float(org[2])
            w, h, d = float(sz[0]), float(sz[1]), float(sz[2])
            inf = float(c.get("inflate") or 0.0)
            crot = c.get("rotation")
            cpiv = c.get("pivot") or [ox + w * 0.5, oy + h * 0.5, oz + d * 0.5]

            cubes_fp.append((
                (round(ox, 2), round(oy, 2), round(oz, 2)),
                (round(w, 2), round(h, 2), round(d, 2)),
                tuple(round(float(x), 1) for x in crot) if crot else (),
            ))

            # Box-UV & Per-Face UV check
            uv = c.get("uv")
            if isinstance(uv, list) and len(uv) >= 2:
                if any(abs(v - round(v)) > 1e-4 for v in (w, h, d)):
                    non_int_sizes.append({"bone": bname, "cube": cube_idx, "size": [w, h, d]})
                u0, v0 = int(math.floor(float(uv[0]))), int(math.floor(float(uv[1])))
                iw, ih, id_ = int(math.floor(w)), int(math.floor(h)), int(math.floor(d))
                box_w = 2 * (id_ + iw)
                box_h = id_ + ih
                if u0 < 0 or v0 < 0 or (u0 + box_w) > tex_w or (v0 + box_h) > tex_h:
                    uv_oob.append({
                        "bone": bname, "cube": cube_idx,
                        "uv": [u0, v0], "box": [box_w, box_h], "tex": [tex_w, tex_h],
                    })
                elif check_uv_grid and iw > 0 and ih > 0 and id_ > 0:
                    face_rects = [
                        (u0 + id_, v0, iw, id_),
                        (u0 + id_ + iw, v0, iw, id_),
                        (u0, v0 + id_, id_, ih),
                        (u0 + id_, v0 + id_, iw, ih),
                        (u0 + id_ + iw, v0 + id_, id_, ih),
                        (u0 + 2 * id_ + iw, v0 + id_, iw, ih),
                    ]
                    hit_other = None
                    for rx, ry, rw, rh in face_rects:
                        for yy in range(ry, ry + rh):
                            for xx in range(rx, rx + rw):
                                key = (xx, yy)
                                prev = uv_owner.get(key)
                                if prev is not None and prev != cube_idx:
                                    hit_other = prev
                                    break
                                uv_owner[key] = cube_idx
                            if hit_other is not None:
                                break
                        if hit_other is not None:
                            break
                    if hit_other is not None and len(uv_overlaps) < 10:
                        uv_overlaps.append({"bone": bname, "cube_a": hit_other, "cube_b": cube_idx})
            elif isinstance(uv, dict):
                # Per-face UV check (Bedrock 1.12+ {"north": {"uv": [u, v], "uv_size": [uw, vh]}, ...})
                # Note: Intentional palette/swatch UV sharing across faces is standard in Per-Face UV,
                # so only validate out-of-bounds UVs here (not Box-UV overlap collisions).
                for fname, fobj in uv.items():
                    if not isinstance(fobj, dict):
                        continue
                    fuv = fobj.get("uv")
                    fsize = fobj.get("uv_size")
                    if not (isinstance(fuv, list) and len(fuv) >= 2 and isinstance(fsize, list) and len(fsize) >= 2):
                        continue
                    u_a = float(fuv[0])
                    v_a = float(fuv[1])
                    u_b = u_a + float(fsize[0])
                    v_b = v_a + float(fsize[1])
                    umin, umax = min(u_a, u_b), max(u_a, u_b)
                    vmin, vmax = min(v_a, v_b), max(v_a, v_b)
                    if umin < -1e-4 or vmin < -1e-4 or umax > tex_w + 1e-4 or vmax > tex_h + 1e-4:
                        uv_oob.append({
                            "bone": bname, "cube": cube_idx, "face": fname,
                            "uv": [umin, vmin], "uv_max": [umax, vmax], "tex": [tex_w, tex_h],
                        })

            x0, x1 = ox - inf, ox + w + inf
            y0, y1 = oy - inf, oy + h + inf
            z0, z1 = oz - inf, oz + d + inf
            corners = [
                (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
            ]
            wc = [transform_chain(_rot_point(pt, cpiv, crot) if crot else pt, bname) for pt in corners]
            for pt in wc:
                if min_y is None or pt[1] < min_y:
                    min_y = pt[1]
            quads = []
            for fid, idxs in (
                (0, (3, 2, 6, 7)), (1, (4, 5, 1, 0)), (2, (0, 1, 2, 3)),
                (3, (5, 4, 7, 6)), (4, (1, 5, 6, 2)), (5, (4, 0, 3, 7)),
            ):
                pts = [wc[i] for i in idxs]
                n = _vnorm(_vcross(_vsub(pts[1], pts[0]), _vsub(pts[3], pts[0])))
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                zs = [p[2] for p in pts]
                quads.append((fid, pts, n, (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))))
            cube_quads.append((bname, quads))
            cube_idx += 1

        pm_fp = ()
        pm = b.get("poly_mesh")
        if isinstance(pm, dict):
            pm_pos = pm.get("positions") or []
            pm_uvs = pm.get("uvs") or []
            pm_polys = pm.get("polys") or []
            norm_uv = bool(pm.get("normalized_uvs", False))
            for pt in pm_pos:
                if isinstance(pt, (list, tuple)) and len(pt) >= 3:
                    wp = transform_chain((float(pt[0]), float(pt[1]), float(pt[2])), bname)
                    if min_y is None or wp[1] < min_y:
                        min_y = wp[1]
            for ui, uv_p in enumerate(pm_uvs):
                if isinstance(uv_p, (list, tuple)) and len(uv_p) >= 2:
                    uu, vv = float(uv_p[0]), float(uv_p[1])
                    if norm_uv:
                        if uu < -1e-4 or vv < -1e-4 or uu > 1.0 + 1e-4 or vv > 1.0 + 1e-4:
                            uv_oob.append({"bone": bname, "poly_uv": ui, "uv": [uu, vv], "normalized": True})
                    else:
                        if uu < -1e-4 or vv < -1e-4 or uu > tex_w + 1e-4 or vv > tex_h + 1e-4:
                            uv_oob.append({"bone": bname, "poly_uv": ui, "uv": [uu, vv], "tex": [tex_w, tex_h]})
            first_p = tuple(round(float(x), 1) for x in pm_pos[0]) if pm_pos else ()
            pm_fp = (len(pm_pos), len(pm_polys), first_p)

        fp_sig.append((
            bname,
            b.get("parent"),
            tuple(round(float(x), 1) for x in (b.get("pivot") or ())),
            tuple(round(float(x), 1) for x in (b.get("rotation") or ())),
            tuple(cubes_fp),
            pm_fp,
        ))

    is_attachable_geo = any(
        isinstance(b, dict) and bool(b.get("binding"))
        for b in bones
    )
    coplanar_pairs = []
    n_cubes = len(cube_quads)
    for i in range(n_cubes):
        for j in range(i + 1, n_cubes):
            hit = False
            for q1 in cube_quads[i][1]:
                for q2 in cube_quads[j][1]:
                    if _quads_coplanar_overlap(q1, q2, eps_plane=eps_plane, eps_ov=0.008):
                        dist = abs(_vdot(q1[2], _vsub(q2[1][0], q1[1][0])))
                        coplanar_pairs.append({
                            "bone_a": cube_quads[i][0],
                            "cube_a": i,
                            "bone_b": cube_quads[j][0],
                            "cube_b": j,
                            "dist": round(dist, 4),
                        })
                        hit = True
                        break
                if hit:
                    break

    fingerprint = hashlib.sha256(repr(fp_sig).encode("utf-8")).hexdigest()[:16]
    return {
        "identifier": gid,
        "cube_count": n_cubes,
        "texture_size": [tex_w, tex_h],
        "is_attachable": is_attachable_geo,
        "min_y": round(min_y, 3) if min_y is not None else 0.0,
        "ground_clip": (not is_attachable_geo and min_y is not None and min_y < -0.15),
        "coplanar_count": len(coplanar_pairs),
        "coplanar_pairs": coplanar_pairs[:10],
        "uv_oob_count": len(uv_oob),
        "uv_oob": uv_oob[:5],
        "uv_overlap_count": len(uv_overlaps),
        "uv_overlaps": uv_overlaps[:5],
        "non_integer_size_count": len(non_int_sizes),
        "fingerprint": fingerprint,
    }


def audit_project_models(project_root, eps_plane=0.035):
    """Audit all Bedrock .geo.json models and .entity.json texture/geometry links inside a project."""
    rp_dirs = []
    seen_rp = set()
    rp_parent = os.path.join(project_root, "resource_packs")
    if os.path.isdir(rp_parent):
        for name in sorted(os.listdir(rp_parent)):
            full = os.path.join(rp_parent, name)
            if os.path.isdir(full) and os.path.isfile(os.path.join(full, "manifest.json")):
                rp_dirs.append(full)
                seen_rp.add(os.path.normcase(os.path.abspath(full)))
    # Also support AddOn project layout (top-level resource_pack_* dirs)
    for name in sorted(os.listdir(project_root)):
        full = os.path.join(project_root, name)
        if not os.path.isdir(full):
            continue
        mf = os.path.join(full, "manifest.json")
        if not os.path.isfile(mf):
            continue
        is_rp = name.lower().startswith("resource_pack")
        if not is_rp:
            try:
                with open(mf, "r", encoding="utf-8-sig") as f:
                    mdata = json.load(f)
                mods = mdata.get("modules") or []
                is_rp = any(isinstance(m, dict) and str(m.get("type", "")).lower() == "resources" for m in mods)
            except Exception:
                is_rp = False
        if is_rp:
            key = os.path.normcase(os.path.abspath(full))
            if key not in seen_rp:
                rp_dirs.append(full)
                seen_rp.add(key)
    if not rp_dirs and os.path.isdir(os.path.join(project_root, "models")):
        rp_dirs.append(project_root)

    geo_reports = []
    geo_by_id = {}
    fingerprints = {}
    duplicate_silhouettes = []
    broken_entity_refs = []
    texture_mismatches = []

    for rp in rp_dirs:
        known_animations = set()
        known_anim_controllers = set()
        known_render_controllers = set()
        for sub_dir, key_field, target_set in (
            ("animations", "animations", known_animations),
            ("animation_controllers", "animation_controllers", known_anim_controllers),
            ("render_controllers", "render_controllers", known_render_controllers),
        ):
            sdir = os.path.join(rp, sub_dir)
            if os.path.isdir(sdir):
                for dirpath, _dirs, files in os.walk(sdir):
                    for fn in sorted(files):
                        if not fn.lower().endswith(".json"):
                            continue
                        try:
                            with open(os.path.join(dirpath, fn), "r", encoding="utf-8-sig") as f:
                                sdata = json.load(f)
                            sec = sdata.get(key_field)
                            if isinstance(sec, dict):
                                target_set.update(sec.keys())
                        except Exception:
                            pass

        models_dir = os.path.join(rp, "models")
        if os.path.isdir(models_dir):
            for dirpath, _dirs, files in os.walk(models_dir):
                for fn in sorted(files):
                    if not fn.lower().endswith(".json"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, project_root).replace("\\", "/")
                    try:
                        with open(fpath, "r", encoding="utf-8-sig") as f:
                            data = json.load(f)
                    except Exception as exc:
                        geo_reports.append({"file": rel, "parse_error": str(exc)})
                        continue
                    for gid, tw, th, bones in _extract_geometries(data):
                        rep = audit_single_geometry(gid, tw, th, bones, eps_plane=eps_plane)
                        rep["file"] = rel
                        geo_reports.append(rep)
                        if gid:
                            geo_by_id[gid] = rep
                        fp = rep["fingerprint"]
                        if fp in fingerprints:
                            duplicate_silhouettes.append({
                                "fingerprint": fp,
                                "first": fingerprints[fp],
                                "duplicate": gid or rel,
                            })
                        else:
                            fingerprints[fp] = gid or rel

        # Cross-check client .entity.json and attachables/*.json -> geometry, render_controllers & PNG texture dimensions
        for sub_folder, root_key in (("entity", "minecraft:client_entity"), ("attachables", "minecraft:attachable")):
            ent_dir = os.path.join(rp, sub_folder)
            if not os.path.isdir(ent_dir):
                continue
            for dirpath, _dirs, files in os.walk(ent_dir):
                for fn in sorted(files):
                    if not fn.lower().endswith(".json"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, project_root).replace("\\", "/")
                    try:
                        with open(fpath, "r", encoding="utf-8-sig") as f:
                            edata = json.load(f)
                    except Exception:
                        continue
                    desc = (edata.get(root_key) or {}).get("description") or {}
                    geos = desc.get("geometry") or {}
                    texs = desc.get("textures") or {}
                    default_geo_rep = None
                    for gkey, gid in geos.items():
                        if isinstance(gid, str) and gid.startswith("geometry."):
                            if gid in geo_by_id:
                                if sub_folder == "attachables":
                                    geo_by_id[gid]["is_attachable"] = True
                                    geo_by_id[gid]["ground_clip"] = False
                                if gkey == "default":
                                    default_geo_rep = geo_by_id[gid]
                            elif not gid.startswith(("geometry.humanoid", "geometry.player", "geometry.pig", "geometry.cow")):
                                broken_entity_refs.append({"file": rel, "kind": "missing_geometry", "ref": gid})
                    anims = desc.get("animations") or {}
                    if isinstance(anims, dict):
                        for _ak, aid in anims.items():
                            if not isinstance(aid, str):
                                continue
                            if aid.startswith("animation.") and not aid.startswith(
                                (
                                    "animation.common.",
                                    "animation.humanoid.",
                                    "animation.player.",
                                    "animation.quadruped.",
                                    "animation.shield.",
                                    "animation.trident.",
                                    "animation.spyglass.",
                                    "animation.bow.",
                                    "animation.crossbow.",
                                    "animation.spear.",
                                )
                            ):
                                if known_animations and aid not in known_animations:
                                    broken_entity_refs.append({"file": rel, "kind": "missing_animation", "ref": aid})
                            elif aid.startswith("controller.animation.") and not aid.startswith(
                                (
                                    "controller.animation.default_custom_shield.",
                                    "controller.animation.shield.",
                                    "controller.animation.trident.",
                                    "controller.animation.bow.",
                                    "controller.animation.crossbow.",
                                    "controller.animation.spear.",
                                    "controller.animation.player.",
                                    "controller.animation.humanoid.",
                                )
                            ):
                                if known_anim_controllers and aid not in known_anim_controllers:
                                    broken_entity_refs.append({"file": rel, "kind": "missing_animation_controller", "ref": aid})
                    rcs = desc.get("render_controllers") or []
                    if isinstance(rcs, list):
                        for rc_entry in rcs:
                            rc_id = rc_entry if isinstance(rc_entry, str) else (next(iter(rc_entry.keys()), "") if isinstance(rc_entry, dict) else "")
                            if rc_id.startswith("controller.render.") and not rc_id.startswith(
                                (
                                    "controller.render.default",
                                    "controller.render.armor",
                                    "controller.render.item_default",
                                    "controller.render.shield",
                                    "controller.render.player",
                                    "controller.render.zombie",
                                    "controller.render.cow",
                                )
                            ):
                                if known_render_controllers and rc_id not in known_render_controllers:
                                    broken_entity_refs.append({"file": rel, "kind": "missing_render_controller", "ref": rc_id})
                    for tkey, tpath in texs.items():
                        if not isinstance(tpath, str):
                            continue
                        norm = tpath.replace("\\", "/").lstrip("/")
                        if norm.startswith(("textures/misc/", "textures/models/armor/")):
                            continue
                        cands = [norm] if norm.lower().endswith((".png", ".tga")) else [norm + ".png", norm + ".tga"]
                        found = None
                        for c in cands:
                            full_t = os.path.join(rp, c)
                            if os.path.isfile(full_t):
                                found = full_t
                                break
                        if not found:
                            broken_entity_refs.append({"file": rel, "kind": "missing_texture", "ref": tpath})
                        elif found.lower().endswith(".png") and default_geo_rep and tkey == "default":
                            dims = _read_png_dimensions(found)
                            if dims and list(dims) != default_geo_rep["texture_size"]:
                                texture_mismatches.append({
                                    "file": rel,
                                    "geometry": default_geo_rep["identifier"],
                                    "geo_tex_size": default_geo_rep["texture_size"],
                                    "png_size": list(dims),
                                })

    coplanar_models = [r for r in geo_reports if r.get("coplanar_count", 0) > 0]
    uv_oob_models = [r for r in geo_reports if r.get("uv_oob_count", 0) > 0]
    uv_overlap_models = [r for r in geo_reports if r.get("uv_overlap_count", 0) > 0]
    non_int_models = [r for r in geo_reports if r.get("non_integer_size_count", 0) > 0]
    clip_models = [r for r in geo_reports if r.get("ground_clip")]
    parse_errors = [r for r in geo_reports if r.get("parse_error")]

    total_issues = (
        sum(r.get("coplanar_count", 0) for r in coplanar_models)
        + len(duplicate_silhouettes)
        + len(uv_oob_models)
        + len(uv_overlap_models)
        + len(non_int_models)
        + len(clip_models)
        + len(broken_entity_refs)
        + len(texture_mismatches)
        + len(parse_errors)
    )
    return {
        "ok": total_issues == 0,
        "project_root": project_root,
        "models_audited": len(geo_reports),
        "unique_silhouettes": len(fingerprints),
        "total_issues": total_issues,
        "summary": {
            "coplanar_z_fighting_models": len(coplanar_models),
            "coplanar_z_fighting_pairs": sum(r.get("coplanar_count", 0) for r in coplanar_models),
            "duplicate_silhouettes": len(duplicate_silhouettes),
            "uv_out_of_bounds_models": len(uv_oob_models),
            "uv_overlap_models": len(uv_overlap_models),
            "non_integer_box_uv_models": len(non_int_models),
            "ground_clipping_models": len(clip_models),
            "broken_entity_refs": len(broken_entity_refs),
            "texture_dimension_mismatches": len(texture_mismatches),
            "parse_errors": len(parse_errors),
        },
        "coplanar_details": [
            {"id": r.get("identifier"), "file": r.get("file"), "count": r.get("coplanar_count"), "pairs": r.get("coplanar_pairs")}
            for r in coplanar_models[:30]
        ],
        "duplicate_silhouettes": duplicate_silhouettes[:30],
        "uv_issues": [
            {"id": r.get("identifier"), "oob": r.get("uv_oob"), "overlaps": r.get("uv_overlaps")}
            for r in (uv_oob_models + uv_overlap_models)[:20]
        ],
        "ground_clipping": [{"id": r.get("identifier"), "min_y": r.get("min_y")} for r in clip_models[:20]],
        "broken_entity_refs": broken_entity_refs[:30],
        "texture_mismatches": texture_mismatches[:20],
        "parse_errors": parse_errors[:20],
    }

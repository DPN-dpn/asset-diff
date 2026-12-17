import glob
import json
import math
import os
import re
import struct
from collections import defaultdict

from .extractor import flatten_texture_hashes, read_vb0_stride
from .ini_parser import parse_mod_dir

BUFFER_KEYS = ("draw_vb", "position_vb", "blend_vb", "texcoord_vb", "ib")

TEXTURE_KEYWORDS = [
    ("Diffuse", ["diffuse", "albedo", "color"]),
    ("NormalMap", ["normalmap", "normal", "noraml"]),
    ("LightMap", ["lightmap", "light"]),
    ("MaterialMap", ["materialmap", "material"]),
    ("GlowMap", ["glowmap", "glow", "emissive"]),
    ("Shadow", ["shadow"]),
]

ROLE_SUFFIX_PATTERNS = [
    r"vertexlimitraise$",
    r"position$",
    r"texcoord$",
    r"blend$",
    r"ib$",
    r"diffuse(?:\.\d+)?$",
    r"normalmap(?:\.\d+)?$",
    r"noramlmap(?:\.\d+)?$",
    r"lightmap(?:\.\d+)?$",
    r"materialmap(?:\.\d+)?$",
    r"glowmap(?:\.\d+)?$",
    r"shadow$",
    r"[abcde]$",
]


def _compute_bbox_from_vb0_txt(filepath):
    """
    vb0.txt 파일의 모든 POSITION 좌표를 읽어 전체 메쉬 바운딩 박스(min, max, center, size)를 계산합니다.
    """
    if not os.path.exists(filepath):
        return None

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    count = 0

    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "POSITION:" not in line or not line.startswith("vb0["):
                    continue
                parts = line.split(":", 1)
                if len(parts) < 2:
                    continue
                vals = parts[1].strip().split(",")
                if len(vals) < 3:
                    continue
                try:
                    x = float(vals[0])
                    y = float(vals[1])
                    z = float(vals[2])
                except ValueError:
                    continue
                if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                    continue
                if x < min_x: min_x = x
                if y < min_y: min_y = y
                if z < min_z: min_z = z
                if x > max_x: max_x = x
                if y > max_y: max_y = y
                if z > max_z: max_z = z
                count += 1
    except OSError:
        return None

    if count == 0:
        return None

    return {
        "min": (min_x, min_y, min_z),
        "max": (max_x, max_y, max_z),
        "center": ((min_x + max_x) * 0.5, (min_y + max_y) * 0.5, (min_z + max_z) * 0.5),
        "size": (max_x - min_x, max_y - min_y, max_z - min_z),
    }


def _compute_bbox_from_position_buf(filepath, stride, max_samples=4000):
    """
    바이너리 Position.buf 파일에서 앞 12바이트(3f: x, y, z)를 샘플링해 바운딩 박스를 계산합니다.
    """
    if not filepath or not os.path.exists(filepath) or not stride or stride < 12:
        return None

    try:
        file_size = os.path.getsize(filepath)
        total_verts = file_size // stride
        if total_verts <= 3:
            return None

        step = max(1, total_verts // max_samples)
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        count = 0

        with open(filepath, "rb") as f:
            for idx in range(0, total_verts, step):
                f.seek(idx * stride)
                chunk = f.read(12)
                if len(chunk) < 12:
                    break
                x, y, z = struct.unpack("<3f", chunk)
                if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                    continue
                if abs(x) > 1e4 or abs(y) > 1e4 or abs(z) > 1e4:
                    continue
                if x < min_x: min_x = x
                if y < min_y: min_y = y
                if z < min_z: min_z = z
                if x > max_x: max_x = x
                if y > max_y: max_y = y
                if z > max_z: max_z = z
                count += 1
    except OSError:
        return None

    if count == 0:
        return None

    return {
        "min": (min_x, min_y, min_z),
        "max": (max_x, max_y, max_z),
        "center": ((min_x + max_x) * 0.5, (min_y + max_y) * 0.5, (min_z + max_z) * 0.5),
        "size": (max_x - min_x, max_y - min_y, max_z - min_z),
    }


def _bbox_similarity(b1, b2):
    """두 바운딩 박스의 3D 위치 및 크기 유사도(0.0 ~ 1.0)를 계산합니다."""
    if not b1 or not b2:
        return 0.0

    u_min = [min(b1["min"][i], b2["min"][i]) for i in range(3)]
    u_max = [max(b1["max"][i], b2["max"][i]) for i in range(3)]
    diag = math.sqrt(sum((u_max[i] - u_min[i]) ** 2 for i in range(3)))
    if diag < 1e-4:
        return 0.0

    center_dist = math.sqrt(sum((b1["center"][i] - b2["center"][i]) ** 2 for i in range(3))) / diag
    size_dist = math.sqrt(sum((b1["size"][i] - b2["size"][i]) ** 2 for i in range(3))) / diag

    sim = 1.0 - (0.65 * center_dist + 0.35 * size_dist)
    return max(0.0, min(1.0, sim))


def _load_asset_profiles(asset_dir):
    hash_file = os.path.join(asset_dir, "hash.json")
    if not os.path.exists(hash_file):
        return {}, {}

    with open(hash_file, "r", encoding="utf-8") as f:
        asset_data = json.load(f)

    profiles = {}
    hash_index = defaultdict(list)  # hash_val -> [(comp_name, hash_type), ...]

    for comp in asset_data:
        c_name = comp["component_name"]
        buf_hashes = {}
        available_types = []

        for key in BUFFER_KEYS:
            val = comp.get(key)
            if val:
                v_low = val.lower()
                buf_hashes[key] = v_low
                available_types.append(key)
                hash_index[v_low].append((c_name, key))

        tex_pairs = [(t[0], t[2].lower()) for t in flatten_texture_hashes(comp.get("texture_hashes", []))]
        tex_map = {}
        for t_type, t_hash in tex_pairs:
            if t_type not in tex_map:
                tex_map[t_type] = t_hash
                available_types.append(t_type)
            hash_index[t_hash].append((c_name, t_type))

        vb0_files = glob.glob(os.path.join(asset_dir, f"*{c_name}*-vb0=*.txt"))
        vb0_stride = read_vb0_stride(vb0_files[0]) if vb0_files else None
        bbox = _compute_bbox_from_vb0_txt(vb0_files[0]) if vb0_files else None

        profiles[c_name] = {
            "name": c_name,
            "buffer_hashes": buf_hashes,
            "texture_hashes": tex_map,
            "all_hashes": set(buf_hashes.values()) | {h for _, h in tex_pairs},
            "available_types": available_types,
            "object_indexes": sorted(comp.get("object_indexes", [])),
            "object_index_counts": comp.get("object_index_counts", []),
            "vb0_stride": vb0_stride,
            "bbox": bbox,
        }

    return profiles, hash_index


def _extract_stem(name):
    """모드 내부 섹션/리소스 이름에서 역할 접미사를 제거해 로컬 그룹 키를 만듭니다."""
    s = name
    for prefix in ("TextureOverride", "ShaderOverride", "Resource"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    s_low = s.lower().strip("._- ")

    changed = True
    while changed:
        changed = False
        for pat in ROLE_SUFFIX_PATTERNS:
            new_s = re.sub(pat, "", s_low)
            if new_s != s_low and len(new_s) >= 2:
                s_low = new_s.strip("._- ")
                changed = True
                break
    return s_low


def _infer_texture_type(sec_name, this_res):
    combined = f"{sec_name} {this_res or ''}".lower()
    for t_type, kws in TEXTURE_KEYWORDS:
        if any(kw in combined for kw in kws):
            return t_type
    return None


def _infer_section_role(sec_name, data, all_ib_hashes):
    """섹션 본문(슬롯/지시어)을 우선으로 역할을 추론합니다."""
    sec_low = sec_name.lower()

    if data.get("override_vertex_count") is not None or data.get("override_byte_stride") is not None:
        return "draw_vb"

    if data.get("vb1"):
        return "texcoord_vb"

    if data.get("vb0") or data.get("vb2"):
        if "position" in sec_low and "blend" not in sec_low:
            return "position_vb"
        if "blend" in sec_low:
            return "blend_vb"
        if data.get("vb2") and not data.get("vb0"):
            return "blend_vb"
        return "position_vb"

    if data.get("ib") or data.get("match_first_index") is not None:
        return "ib"

    if data.get("this_res"):
        return _infer_texture_type(sec_name, data.get("this_res"))

    if data.get("hash") in all_ib_hashes:
        return "ib"

    # 본문에 필드가 비어 있는 VertexLimitRaise 등 보조 추론
    if "vertexlimit" in sec_low:
        return "draw_vb"
    if sec_low.endswith("ib"):
        return "ib"

    return None


def _group_mod_sections(overrides, resources):
    """
    모드 내 섹션들을 파츠 단위로 클러스터링합니다.
    (동일 IB 해시, 동일 버텍스 수, 동일 로컬 리소스/섹션 스템 활용)
    """
    sec_names = list(overrides.keys())
    parent = {s: s for s in sec_names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 1. 같은 ini_dir 내에서 동일한 hash를 공유하는 섹션 묶기 (IB + A + B + C 등)
    by_dir_hash = defaultdict(list)
    # 2. 같은 ini_dir 내에서 동일한 로컬 스템 묶기
    by_dir_stem = defaultdict(list)
    # 3. 같은 ini_dir 내에서 동일한 비자명 버텍스 수(> 3) 묶기
    by_dir_vcount = defaultdict(list)

    for sec_name, data in overrides.items():
        ini_dir = data.get("ini_dir", "")
        h = data.get("hash")
        if h:
            by_dir_hash[(ini_dir, h)].append(sec_name)

        stem = _extract_stem(sec_name)
        if stem:
            by_dir_stem[(ini_dir, stem)].append(sec_name)

        # 리소스 이름 기반 스템도 연결
        for r_key in ("vb0", "vb1", "vb2", "ib", "this_res"):
            r_name = data.get(r_key)
            if r_name and r_name.lower() != "null":
                r_stem = _extract_stem(r_name)
                if r_stem:
                    by_dir_stem[(ini_dir, r_stem)].append(sec_name)

        # 버텍스 수 추출 (draw / override_vertex_count / buf 파일크기÷stride)
        v_counts = set()
        for vc_key in ("draw_vertex_count", "override_vertex_count"):
            vc = data.get(vc_key)
            if vc and vc > 3:
                v_counts.add(vc)

        for r_key in ("vb0", "vb1", "vb2"):
            r_name = data.get(r_key)
            if r_name and r_name in resources:
                r_info = resources[r_name]
                stride = r_info.get("stride")
                fpath = r_info.get("full_path")
                if stride and stride > 0 and fpath and os.path.exists(fpath):
                    try:
                        vc = os.path.getsize(fpath) // stride
                        if vc > 3:
                            v_counts.add(vc)
                    except OSError:
                        pass

        for vc in v_counts:
            by_dir_vcount[(ini_dir, vc)].append(sec_name)

    for group in by_dir_hash.values():
        for s in group[1:]:
            union(group[0], s)

    for group in by_dir_stem.values():
        for s in group[1:]:
            union(group[0], s)

    for group in by_dir_vcount.values():
        # 너무 많은 섹션이 우연히 같은 버텍스 수일 경우 방지 (보통 한 파츠는 1~6개 섹션)
        if 2 <= len(group) <= 8:
            for s in group[1:]:
                union(group[0], s)

    clusters = defaultdict(list)
    for sec_name in sec_names:
        clusters[find(sec_name)].append(sec_name)

    return list(clusters.values())


def suggest_mod_mappings(mod_dir, asset_dir, parsed_ini=None):
    """
    모드 폴더(Old Mod)와 신규 에셋 폴더(New Asset)를 다중 단서(해시, 슬롯 역할,
    버텍스 수 그룹핑, 인덱스 패턴, Position.buf 바운딩 박스, Stride, 주석 등)로 분석해
    각 INI 섹션의 추천 매핑을 반환합니다.

    반환 형식:
    {
        "section_name": {
            "part": "Face",
            "type": "texcoord_vb",
            "confidence": "높음" | "보통" | "낮음",
            "score": 120,
            "reasons": ["해시 일치(draw_vb)", "인덱스 구조 일치"]
        },
        ...
    }
    """
    profiles, hash_index = _load_asset_profiles(asset_dir)
    if not profiles:
        return {}

    if parsed_ini is None:
        parsed_ini = parse_mod_dir(mod_dir)

    overrides = parsed_ini.get("overrides", {})
    resources = parsed_ini.get("resources", {})
    if not overrides:
        return {}

    # IB 해시 집합 수집 (handling = skip 만 있는 ...IB 섹션 식별용)
    all_ib_hashes = set()
    for data in overrides.values():
        if data.get("ib") or data.get("match_first_index") is not None:
            if data.get("hash"):
                all_ib_hashes.add(data["hash"])

    clusters = _group_mod_sections(overrides, resources)

    # 각 클러스터의 특징 추출
    cluster_features = []
    for idx, sec_list in enumerate(clusters):
        hashes = set()
        comment_hashes = set()
        first_indexes = set()
        index_counts = []
        slot_strides = {}
        override_byte_stride = None
        bbox = None
        stems = set()

        for sec_name in sec_list:
            data = overrides[sec_name]
            if data.get("hash"):
                hashes.add(data["hash"])
            for ch in data.get("comment_hashes", []):
                comment_hashes.add(ch)
            if data.get("match_first_index") is not None:
                first_indexes.add(data["match_first_index"])
            if data.get("match_index_count") is not None:
                index_counts.append(data["match_index_count"])

            st = _extract_stem(sec_name)
            if st:
                stems.add(st)

            for vb_slot in ("vb0", "vb1", "vb2"):
                res_name = data.get(vb_slot)
                if res_name and res_name in resources:
                    r_info = resources[res_name]
                    if vb_slot not in slot_strides and r_info.get("stride"):
                        slot_strides[vb_slot] = r_info["stride"]
                    if vb_slot == "vb0" and bbox is None and r_info.get("full_path") and r_info.get("stride"):
                        bbox = _compute_bbox_from_position_buf(r_info["full_path"], r_info["stride"])

            if override_byte_stride is None and data.get("override_byte_stride"):
                override_byte_stride = data["override_byte_stride"]

        combined_stride = None
        if all(s in slot_strides for s in ("vb0", "vb1", "vb2")):
            combined_stride = slot_strides["vb0"] + slot_strides["vb1"] + slot_strides["vb2"]
        elif override_byte_stride:
            combined_stride = override_byte_stride

        cluster_features.append({
            "id": idx,
            "sections": sec_list,
            "hashes": hashes,
            "comment_hashes": comment_hashes,
            "first_indexes": sorted(first_indexes),
            "index_counts": index_counts,
            "vb0_stride": combined_stride,
            "bbox": bbox,
            "stems": stems,
        })

    # (cluster, component) 모든 조합 점수화
    candidates = []
    for cf in cluster_features:
        for c_name, prof in profiles.items():
            score = 0
            reasons = []

            # 1. 생존 해시 일치 (+100 / 개)
            matched_hashes = cf["hashes"] & prof["all_hashes"]
            if matched_hashes:
                score += 100 * len(matched_hashes)
                reasons.append(f"해시 일치 {len(matched_hashes)}건")

            # 2. 주석 내 원본 덤프 해시 일치 (+60 / 개)
            matched_comments = cf["comment_hashes"] & prof["all_hashes"]
            if matched_comments:
                score += 60 * len(matched_comments)
                reasons.append("주석 해시 일치")

            # 3. 인덱스 패턴 일치
            c_idxs = cf["first_indexes"]
            p_idxs = prof["object_indexes"]
            if c_idxs and p_idxs:
                if len(p_idxs) > 1 and c_idxs == p_idxs:
                    score += 55
                    reasons.append(f"인덱스 구조 일치 {c_idxs}")
                elif len(p_idxs) > 1 and len(c_idxs) == len(p_idxs):
                    score += 20
                    reasons.append(f"서브섹션 수 일치({len(c_idxs)})")
                elif c_idxs == [0] and p_idxs == [0]:
                    score += 5

            # 4. 바운딩 박스 유사도 (+0 ~ +40)
            if cf["bbox"] and prof["bbox"]:
                sim = _bbox_similarity(cf["bbox"], prof["bbox"])
                if sim >= 0.45:
                    pts = int(round(sim * 40))
                    score += pts
                    reasons.append(f"메쉬 위치 유사({int(sim * 100)}%)")

            # 5. Stride 일치 (+10)
            if cf["vb0_stride"] is not None and prof["vb0_stride"] is not None:
                if cf["vb0_stride"] == prof["vb0_stride"]:
                    score += 10
                    reasons.append(f"Stride 일치({cf['vb0_stride']})")

            # 6. 보조 이름 힌트 (+25, 이름이 다를 때도 위 1~5만으로 매칭됨)
            c_low = c_name.lower()
            if len(c_low) >= 2 and any(
                st.endswith(c_low) or re.search(rf"(^|[^a-z0-9]){re.escape(c_low)}($|[^a-z0-9])", st)
                for st in cf["stems"]
            ):
                score += 25
                reasons.append("이름 힌트")

            if score >= 25:
                candidates.append((score, cf["id"], c_name, reasons))

    # 높은 점수부터 1:1 할당 (단, 해시 일치가 있는 경우는 다른 클러스터와 공존 가능)
    candidates.sort(key=lambda x: x[0], reverse=True)
    assigned_cluster = {}   # cluster_id -> (comp_name, score, reasons)
    claimed_components = {} # comp_name -> best_score

    for score, cid, c_name, reasons in candidates:
        if cid in assigned_cluster:
            continue
        # 이미 훨씬 높은 점수의 클러스터가 해당 컴포넌트를 선점했다면,
        # 직접 해시 일치가 없는 약한 후보는 건너뜀 (오매칭 방지)
        if c_name in claimed_components:
            has_direct_hash = any("해시 일치" in r for r in reasons)
            if not has_direct_hash:
                continue
        assigned_cluster[cid] = (c_name, score, reasons)
        if c_name not in claimed_components:
            claimed_components[c_name] = score

    # 클러스터 매칭 결과를 개별 섹션 매핑으로 전개
    suggestions = {}
    for cf in cluster_features:
        cid = cf["id"]
        if cid not in assigned_cluster:
            # 클러스터는 미매칭이지만 개별 섹션이 단독으로 해시 완전 일치하는 경우 처리
            for sec_name in cf["sections"]:
                h = overrides[sec_name].get("hash")
                if h and h in hash_index and len(hash_index[h]) == 1:
                    c_name, h_type = hash_index[h][0]
                    suggestions[sec_name] = {
                        "part": c_name,
                        "type": h_type,
                        "confidence": "높음",
                        "score": 100,
                        "reasons": ["해시 완전 일치"],
                    }
            continue

        c_name, cluster_score, cluster_reasons = assigned_cluster[cid]
        prof = profiles[c_name]

        # 1차: 해시 완전 일치 섹션 우선 확정
        used_vb_roles = set()
        section_temp = {}
        for sec_name in cf["sections"]:
            data = overrides[sec_name]
            h = data.get("hash")
            exact_type = None
            if h:
                for b_key, b_hash in prof["buffer_hashes"].items():
                    if b_hash == h:
                        exact_type = b_key
                        break
                if not exact_type:
                    for t_type, t_hash in prof["texture_hashes"].items():
                        if t_hash == h:
                            exact_type = t_type
                            break

            if exact_type:
                used_vb_roles.add(exact_type)
                section_temp[sec_name] = (exact_type, "높음", max(cluster_score, 100), ["해시 완전 일치"] + [r for r in cluster_reasons if "해시 일치" not in r])
            else:
                section_temp[sec_name] = None

        # 2차: 나머지 섹션 역할 추론
        for sec_name in cf["sections"]:
            if section_temp[sec_name] is not None:
                continue
            data = overrides[sec_name]
            role = _infer_section_role(sec_name, data, all_ib_hashes)
            if not role:
                continue

            # blend_vb / position_vb 상호 보완
            if role == "position_vb" and "position_vb" in used_vb_roles and "blend_vb" not in used_vb_roles:
                role = "blend_vb"
            elif role == "blend_vb" and "blend_vb" in used_vb_roles and "position_vb" not in used_vb_roles:
                role = "position_vb"

            if role not in prof["available_types"]:
                continue

            if cluster_score >= 80:
                conf = "높음"
            elif cluster_score >= 45:
                conf = "보통"
            else:
                conf = "낮음"

            section_temp[sec_name] = (role, conf, cluster_score, list(cluster_reasons))

        for sec_name, info in section_temp.items():
            if info is None:
                continue
            h_type, conf, sc, r_list = info
            suggestions[sec_name] = {
                "part": c_name,
                "type": h_type,
                "confidence": conf,
                "score": sc,
                "reasons": r_list,
            }

    return suggestions

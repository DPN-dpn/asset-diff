import json

SCRIPT_TEMPLATE = r'''import os
import struct
import re
import shutil

DIFF_DATA = {diff_data}

BACKED_UP = set()

def backup_file(filepath):
    abs_path = os.path.abspath(filepath)
    if abs_path in BACKED_UP:
        return
    backup_path = filepath + ".bak"
    if not os.path.exists(backup_path):
        shutil.copy2(filepath, backup_path)
        print(f"[*] 백업 생성됨: {backup_path}")
    BACKED_UP.add(abs_path)

def get_hash(section_content):
    match = re.search(r"^\s*hash\s*=\s*([0-9a-fA-F]+)", section_content, flags=re.MULTILINE)
    return match.group(1).lower() if match else None

def get_value(section_content, key):
    code_body = "\n".join(line.split(";", 1)[0] for line in section_content.splitlines())
    match = re.search(rf"\b{re.escape(key)}\s*=\s*([^\n\r]+)", code_body)
    return match.group(1).strip() if match else None

def get_section_name(header):
    return header.strip().strip("[]").strip()

def resolve_path(ini_dir, filename):
    if os.path.isabs(filename):
        return filename
    return os.path.normpath(os.path.join(ini_dir, filename))

def process_buf_file(filepath, mapping):
    if not os.path.exists(filepath):
        print(f"[-] 파일 없음: {filepath}")
        return

    with open(filepath, 'rb') as f:
        data = bytearray(f.read())

    stride = 32
    changed = False
    for offset in range(0, len(data), stride):
        if offset + 28 >= len(data):
            break
        for i in (16, 20, 24, 28):
            byte_index = offset + i
            val_str = str(data[byte_index])
            if val_str in mapping:
                data[byte_index] = int(mapping[val_str])
                changed = True

    if changed:
        backup_file(filepath)
        with open(filepath, 'wb') as f:
            f.write(data)
        print(f"  - [버퍼] {filepath} 내부 뼈대 인덱스 수정 완료")

def process_layout_changes(sections, diffs, ini_dir):
    layout_changes = diffs.get("LAYOUT_CHANGES", {})
    if not layout_changes:
        return

    for comp_name, layout in layout_changes.items():
        new_hash = (layout.get("new_hash") or "").lower()
        if not new_hash:
            continue

        target_resource_names = []
        for i in range(1, len(sections), 2):
            if get_hash(sections[i+1]) == new_hash:
                for vb in ('vb0', 'vb1', 'vb2', 'vb3', 'vb4'):
                    res = get_value(sections[i+1], vb)
                    if res:
                        target_resource_names.append(res)
                break

        if not target_resource_names:
            continue

        resources = []
        for res_name in target_resource_names:
            for i in range(1, len(sections), 2):
                if get_section_name(sections[i]) == res_name:
                    stride = get_value(sections[i+1], "stride")
                    filename = get_value(sections[i+1], "filename")
                    if stride and filename:
                        resources.append({
                            "name": res_name,
                            "stride": int(stride),
                            "filename": resolve_path(ini_dir, filename),
                            "section_idx": i + 1,
                            "offset_delta": 0,
                        })
                    break

        current_offset = 0
        for res in resources:
            res["start_offset"] = current_offset
            current_offset += res["stride"]
            res["end_offset"] = current_offset

        if current_offset != layout.get("old_stride"):
            print(f"[-] [경고] {comp_name}의 버퍼 총합({current_offset})이 분석된 구버전 stride({layout.get('old_stride')})와 다릅니다. 자동 레이아웃 변환 생략.")
            continue

        for change in layout.get("changes", []):
            old_off = change.get("old_offset")
            old_size = change.get("old_size")
            new_size = change.get("new_size")
            old_struct = change.get("old_struct")
            new_struct = change.get("new_struct")

            if old_off is None or not old_size or not new_size or not old_struct or not new_struct:
                continue

            target_res = None
            for res in resources:
                if res["start_offset"] <= old_off < res["end_offset"]:
                    target_res = res
                    break

            if not target_res:
                continue

            local_off = (old_off - target_res["start_offset"]) + target_res["offset_delta"]
            filepath = target_res["filename"]

            if not os.path.exists(filepath):
                print(f"[-] 버퍼 파일 없음: {filepath}")
                continue

            backup_file(filepath)
            print(f"[+] 제네릭 버퍼 구조 변환 중 ({change.get('semantic')}): {filepath}")

            old_stride = target_res["stride"]
            size_diff = new_size - old_size
            new_stride = old_stride + size_diff

            with open(filepath, 'rb') as f:
                data = f.read()

            new_data = bytearray()
            for offset in range(0, len(data), old_stride):
                chunk = data[offset:offset + old_stride]
                if len(chunk) < old_stride:
                    break

                before = chunk[:local_off]
                target_bytes = chunk[local_off:local_off + old_size]
                after = chunk[local_off + old_size:]

                try:
                    old_vals = struct.unpack(old_struct, target_bytes)
                    if change.get("old_type") == "unorm" and change.get("new_type") == "float":
                        new_vals = [v / 255.0 for v in old_vals]
                    elif change.get("old_type") == "float" and change.get("new_type") == "unorm":
                        new_vals = [max(0, min(255, int(round(v * 255.0)))) for v in old_vals]
                    else:
                        new_vals = old_vals
                    new_bytes = struct.pack(new_struct, *new_vals)
                    new_data.extend(before + new_bytes + after)
                except Exception as e:
                    print(f"[-] 구조체 변환 실패: {e}")
                    new_data.extend(chunk)

            with open(filepath, 'wb') as f:
                f.write(new_data)

            sec_body = sections[target_res["section_idx"]]
            sec_body, _ = re.subn(rf"\bstride\s*=\s*{old_stride}\b", f"stride = {new_stride}", sec_body)
            sections[target_res["section_idx"]] = sec_body
            target_res["stride"] = new_stride
            target_res["offset_delta"] += size_diff
            print(f"  - [INI 업데이트] {filepath}의 stride가 {old_stride}에서 {new_stride}로 변경되었습니다.")

def main():
    print("=== 모드 자동 업데이트 시작 ===")
    ini_files = []
    for root, _, files in os.walk("."):
        for f in files:
            low = f.lower()
            if low.endswith(".ini") and not low.startswith("disabled") and not low.startswith("desktop"):
                ini_files.append(os.path.join(root, f))

    if not ini_files:
        print("[-] 현재 폴더에 .ini 파일이 없습니다.")
        os.system("pause")
        return

    # 모든 DIFF_DATA의 해시 매핑을 통합해 단일 패스 치환 (연쇄 치환 방지 + 대소문자 무시)
    combined_hash_map = {}
    for diffs in DIFF_DATA.values():
        for old_h, new_h in diffs.get("HASH_MAPPING", {}).items():
            if old_h and new_h and old_h.lower() != new_h.lower():
                combined_hash_map[old_h.lower()] = new_h

    hash_pattern = None
    if combined_hash_map:
        hash_pattern = re.compile(
            r"\b(" + "|".join(re.escape(h) for h in combined_hash_map.keys()) + r")\b",
            flags=re.IGNORECASE,
        )

    for ini_file in ini_files:
        print(f"[+] 분석 중: {ini_file}")
        ini_dir = os.path.dirname(ini_file) or "."
        with open(ini_file, 'r', encoding='utf-8', errors='ignore') as f:
            original_content = f.read()

        content = original_content

        if hash_pattern:
            replaced_counts = {}
            def _replace_hash(match):
                key = match.group(1).lower()
                new_h = combined_hash_map[key]
                replaced_counts[(key, new_h)] = replaced_counts.get((key, new_h), 0) + 1
                return new_h

            content = hash_pattern.sub(_replace_hash, content)
            for (old_h, new_h), count in replaced_counts.items():
                print(f"  - [해시 치환] {old_h} ➔ {new_h} ({count}곳)")

        sections = re.split(r'(^\[.*?\])', content, flags=re.MULTILINE)

        for diffs in DIFF_DATA.values():
            index_changes = diffs.get("INDEX_CHANGES", {})
            vertex_mapping = diffs.get("VERTEX_GROUP_MAPPING", {})

            for part, changes in index_changes.items():
                new_ib_hash = (changes.get("new_ib_hash") or "").lower()
                if not new_ib_hash:
                    continue
                for i in range(1, len(sections), 2):
                    sec_body = sections[i + 1]
                    if get_hash(sec_body) == new_ib_hash:
                        for section_key, values in changes.items():
                            if section_key in ("old_ib_hash", "new_ib_hash"):
                                continue

                            old_first = new_first = old_cnt = new_cnt = None
                            if "match_first_index" in values:
                                old_first, new_first = values["match_first_index"].split(" -> ")
                            if "match_index_count" in values:
                                old_cnt, new_cnt = values["match_index_count"].split(" -> ")

                            matched_this_section = False
                            if old_first and new_first and old_first != new_first and old_first != "None":
                                pat = rf"\bmatch_first_index\s*=\s*{re.escape(old_first)}\b"
                                sec_body, count = re.subn(pat, f"match_first_index = {new_first}", sec_body)
                                if count > 0:
                                    print(f"  - [인덱스 치환] match_first_index: {old_first} ➔ {new_first}")
                                    matched_this_section = True
                            if old_cnt and new_cnt and old_cnt != new_cnt and old_cnt != "None":
                                pat = rf"\bmatch_index_count\s*=\s*{re.escape(old_cnt)}\b"
                                sec_body, count = re.subn(pat, f"match_index_count = {new_cnt}", sec_body)
                                if count > 0:
                                    print(f"  - [카운트 치환] match_index_count: {old_cnt} ➔ {new_cnt}")
                                    matched_this_section = True

                            if matched_this_section:
                                sections[i + 1] = sec_body
                                break

            for part, v_map in vertex_mapping.items():
                new_blend_hash = (v_map.get("new_blend_hash") or "").lower()
                mapping = v_map.get("mapping", {})
                if not new_blend_hash or not mapping:
                    continue

                target_resource = None
                for i in range(1, len(sections), 2):
                    if get_hash(sections[i + 1]) == new_blend_hash:
                        target_resource = get_value(sections[i + 1], "vb2")
                        break

                if target_resource:
                    buf_filename = None
                    for i in range(1, len(sections), 2):
                        if get_section_name(sections[i]) == target_resource:
                            buf_filename = get_value(sections[i + 1], "filename")
                            break
                    if buf_filename:
                        process_buf_file(resolve_path(ini_dir, buf_filename), mapping)

            process_layout_changes(sections, diffs, ini_dir)

        new_content = "".join(sections)
        if original_content != new_content:
            backup_file(ini_file)
            with open(ini_file, 'w', encoding='utf-8') as f:
                f.write(new_content)
            print(f"[+] {ini_file} 수정 및 저장 완료!")
        else:
            print(f"[-] {ini_file} 변경 사항 없음.")

    print("=== 업데이트 완료! ===")
    os.system("pause")

if __name__ == "__main__":
    main()
'''


def generate_script(diff_data, output_path):
    data_str = json.dumps(diff_data, indent=4, ensure_ascii=False)
    final_script = SCRIPT_TEMPLATE.replace("{diff_data}", data_str)

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(final_script)

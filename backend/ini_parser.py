import os
import re


def collect_mod_ini_files(mod_dir):
    """모드 폴더 하위의 활성 .ini 파일 목록을 수집합니다 (desktop/disabled 제외)."""
    ini_files = []
    if not mod_dir or not os.path.exists(mod_dir):
        return ini_files
    for root, _, files in os.walk(mod_dir):
        for f in files:
            low = f.lower()
            if low.endswith(".ini") and not low.startswith("desktop") and not low.startswith("disabled"):
                ini_files.append(os.path.join(root, f))
    return ini_files


def parse_mod_dir(mod_dir):
    """모드 폴더 내 모든 활성 .ini 파일을 파싱해 하나의 딕셔너리로 병합합니다."""
    merged = {"overrides": {}, "resources": {}}
    for ini_path in collect_mod_ini_files(mod_dir):
        parsed = parse_ini_for_diff(ini_path)
        merged["overrides"].update(parsed.get("overrides", {}))
        merged["resources"].update(parsed.get("resources", {}))
    return merged


def parse_ini_for_diff(ini_path):
    """
    모드 폴더의 .ini 파일을 파싱하여 [TextureOverride...] 및 [ShaderOverride...] 섹션들 중에서
    hash 값이 정의된 섹션 정보를 추출하고, [Resource...] 섹션의 설정도 파싱합니다.
    """
    result = {
        "overrides": {},
        "resources": {}
    }
    
    if not os.path.exists(ini_path):
        return result

    with open(ini_path, 'r', encoding='utf-8', errors='ignore') as f:
        content = f.read()

    # 섹션 단위 분리
    sections_raw = re.split(r'(^\[.*?\])', content, flags=re.MULTILINE)
    
    all_sections_data = {}
    for i in range(1, len(sections_raw), 2):
        sec_name_raw = sections_raw[i].strip()
        sec_body = sections_raw[i+1] if i+1 < len(sections_raw) else ""
        sec_name = sec_name_raw.strip('[]')
        all_sections_data[sec_name] = sec_body

    # 1. Resource 파싱
    ini_dir = os.path.dirname(ini_path)
    for sec_name, sec_body in all_sections_data.items():
        if sec_name.startswith("Resource"):
            code_body = "\n".join(line.split(";", 1)[0] for line in sec_body.splitlines())
            res_info = {"ini_dir": ini_dir}
            stride_match = re.search(r'\bstride\s*=\s*([0-9]+)', code_body)
            if stride_match:
                res_info["stride"] = int(stride_match.group(1))
            
            filename_match = re.search(r'\bfilename\s*=\s*([^\n\r]+)', code_body)
            if filename_match:
                fname = filename_match.group(1).strip()
                res_info["filename"] = fname
                res_info["full_path"] = os.path.normpath(os.path.join(ini_dir, fname))
                
            if len(res_info) > 1:
                result["resources"][sec_name] = res_info

    # 2. Texture/Shader Override 순회
    for sec_name, sec_body in all_sections_data.items():
        if not (sec_name.startswith("TextureOverride") or sec_name.startswith("ShaderOverride")):
            continue
            
        hash_match = re.search(r'^\s*hash\s*=\s*([0-9a-fA-F]+)', sec_body, flags=re.MULTILINE)
        if hash_match:
            hash_val = hash_match.group(1).lower()
            # 주석 제거된 본문 (코드 라인에서만 key=value 파싱)
            code_body = "\n".join(line.split(";", 1)[0] for line in sec_body.splitlines())
            hints = []
            override_data = {
                "hash": hash_val,
                "hints": "",
                "ini_path": ini_path,
                "ini_dir": ini_dir,
                "match_first_index": None,
                "match_index_count": None,
                "vb0": None,
                "vb1": None,
                "vb2": None,
                "ib": None,
                "this_res": None,
                "ps_textures": {},
                "draw_vertex_count": None,
                "override_vertex_count": None,
                "override_byte_stride": None,
                "handling": None,
                "comment_hashes": [],
            }
            
            # 주요 필드 및 힌트 추출 (주석 제외)
            for key in [
                'vb0', 'vb1', 'vb2', 'ib', 'handling', 'draw', 'drawindexed',
                'match_first_index', 'match_index_count',
                'override_vertex_count', 'override_byte_stride', 'this'
            ]:
                val_match = re.search(rf'\b{key}\s*=\s*([^\n\r]+)', code_body)
                if val_match:
                    val = val_match.group(1).strip()
                    hints.append(f"{key} = {val}")
                    
                    if key == "match_first_index":
                        try:
                            override_data["match_first_index"] = int(val)
                        except ValueError:
                            pass
                    elif key == "match_index_count":
                        try:
                            override_data["match_index_count"] = int(val)
                        except ValueError:
                            pass
                    elif key == "override_vertex_count":
                        try:
                            override_data["override_vertex_count"] = int(val)
                        except ValueError:
                            pass
                    elif key == "override_byte_stride":
                        try:
                            override_data["override_byte_stride"] = int(val)
                        except ValueError:
                            pass
                    elif key == "draw":
                        draw_parts = val.split(",")
                        try:
                            override_data["draw_vertex_count"] = int(draw_parts[0].strip())
                        except ValueError:
                            pass
                    elif key == "this":
                        override_data["this_res"] = val
                    elif key == "handling":
                        override_data["handling"] = val
                    elif key in ["vb0", "vb1", "vb2", "ib"]:
                        override_data[key] = val

            # ps-t* 텍스처 바인딩 추출 (주석 제외)
            for ps_match in re.finditer(r'\b(ps-t\d+)\s*=\s*([^\n\r]+)', code_body):
                override_data["ps_textures"][ps_match.group(1)] = ps_match.group(2).strip()

            # 주석 내 덤프 해시 힌트 추출 (예: ; 0Dialyn0HA-vb0=a486f1bb.txt)
            for cm in re.finditer(r';[^\n\r]*-(?:vb0|ib)=([0-9a-fA-F]{6,16})', sec_body):
                ch = cm.group(1).lower()
                if ch not in override_data["comment_hashes"]:
                    override_data["comment_hashes"].append(ch)
                    
            # run = CommandList... 추적 (주석 제외)
            run_matches = re.finditer(r'\brun\s*=\s*([^\n\r]+)', code_body)
            for rm in run_matches:
                run_target = rm.group(1).strip()
                hints.append(f"run = {run_target}")
                if run_target in all_sections_data:
                    target_code = "\n".join(line.split(";", 1)[0] for line in all_sections_data[run_target].splitlines())
                    for sub_key in ['vb0', 'vb1', 'vb2', 'ib', 'this']:
                        sub_val_match = re.search(rf'\b{sub_key}\s*=\s*([^\n\r]+)', target_code)
                        if sub_val_match:
                            sub_val = sub_val_match.group(1).strip()
                            hints.append(f"  -> [{run_target}] {sub_key} = {sub_val}")
                            if sub_key in ["vb0", "vb1", "vb2", "ib"] and not override_data[sub_key]:
                                override_data[sub_key] = sub_val
                            elif sub_key == "this" and not override_data["this_res"]:
                                override_data["this_res"] = sub_val
                                
            override_data["hints"] = "\n".join(hints)
            result["overrides"][sec_name] = override_data
            
    return result

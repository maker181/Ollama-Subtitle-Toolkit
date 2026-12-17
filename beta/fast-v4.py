#!/usr/bin/env python3
"""
fast-v3-2.5b.py — 專為 1.5B～3B 小模型（如 Qwen 2.5B / 3B）與低硬體電腦最佳化的 Ollama 字幕翻譯器

設計重點：
1. 小批次 5 句 + 前文 2 句只讀參考：速度比逐行快約 5 倍，同時避免小模型在長批次中掉行/掉字。
2. 精簡標記格式 `[ID] 譯文`（而非複雜 JSON）：小模型格式遵循度最高、最省 Token。
3. 動態詞彙表注入：可載入與 fast-v3-4b.py 共用的 `.glossary.json`（或 `.txt`），只注入「本批實際出現」的人名/專有名詞，避免 2.5B 亂翻人名又不會撐爆 Prompt。
4. 防掉字/防重複迴圈/防英文殘留校驗：單句異常自動切換單句重試並微調 repeat_penalty，徹底避免 `嘶嘶嘶嘶嘶嘶` 或漏翻。
5. 真正斷點續傳（`.progress.json`）＋ 嚴格保留原索引與時間戳 ＋ 完成自動檢驗。
6. 僅依賴 `requests`（若已安裝 `opencc` 會自動啟用 `s2twp` 繁體兜底，未安裝亦可直接執行）。
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from typing import Dict, List, Optional, Tuple

import requests

# --- 預設設定（針對 2.5B / 3B 與低記憶體環境微調） ---
OLLAMA_API_BASE = "http://localhost:11434"
OLLAMA_CHAT_URL = f"{OLLAMA_API_BASE}/api/chat"
OLLAMA_TAGS_URL = f"{OLLAMA_API_BASE}/api/tags"

BATCH_SIZE = 5          # 2.5B 黃金批次大小：兼顧速度與防掉字
CTX_BEFORE = 2          # 附帶前 2 句只讀上下文，防止跨行斷句
NUM_CTX = 2048          # 低記憶體友善的 Context 視窗
TIMEOUT = 120           # 避免首次冷啟動載入模型超過 30 秒而漏翻第一句
KEEP_ALIVE = "10m"      # 保持模型常駐記憶體，減少反覆卸載延遲
SAVE_SRT_EVERY = 5      # 每完成幾批就同步更新一次輸出 SRT
LINE_BREAK_TOKEN = " || "

# 常見英文非人名停用詞（用於自動偵測高頻專有名詞）
STOP_CAPS = {
    "The", "And", "But", "For", "Not", "You", "Your", "They", "This", "That",
    "There", "Here", "What", "When", "Where", "Who", "Why", "How", "Yes", "No",
    "All", "Are", "Was", "Were", "Have", "Has", "Had", "Will", "Would", "Could",
    "Should", "Can", "May", "Must", "Let", "Come", "Take", "Give", "Make", "See",
    "Look", "Know", "Tell", "Speak", "Stay", "Hold", "Pull", "Back", "Now", "Then",
    "Just", "Only", "Very", "More", "Most", "Some", "Any", "From", "With", "Into",
    "About", "After", "Before", "Under", "Over", "Again", "Still", "Well", "Good",
    "Thank", "Please", "Sorry", "Hello", "Hey", "Aye", "Hmm", "Agh", "Whoa",
    "She", "His", "Her", "Him", "Our", "Their", "Its", "Don", "Didn", "Won",
    "Isn", "Aren", "Wasn", "Because", "Though", "While", "Until", "Since",
    "Today", "Tomorrow", "Tonight", "Never", "Always", "Nothing", "Everything",
}

# 可選 OpenCC（將極少數漏網簡體字轉為台灣繁體）
try:
    from opencc import OpenCC  # type: ignore
    _OPENCC = OpenCC("s2twp")
except Exception:
    _OPENCC = None


# ==================== SRT 解析、寫出與驗證 ====================

def parse_srt(path: str) -> List[Dict]:
    raw = open(path, "rb").read()
    text = None
    for enc in ("utf-8-sig", "utf-8", "cp950", "gb18030"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError(f"無法解碼字幕檔：{path}")

    blocks = [b for b in re.split(r"\r?\n\r?\n+", text.strip()) if b.strip()]
    entries: List[Dict] = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 2 or "-->" not in lines[1]:
            continue
        idx_str = lines[0].strip()
        ts_str = lines[1].strip()
        body = "\n".join(lines[2:])
        entries.append({
            "id": int(idx_str) if idx_str.isdigit() else len(entries) + 1,
            "idx_str": idx_str,
            "ts_str": ts_str,
            "text": body,
        })
    return entries


def write_srt(entries: List[Dict], translations: Dict[str, str], out_path: str) -> None:
    blocks = []
    for e in entries:
        key = str(e["id"])
        txt = translations.get(key, e["text"])
        # 確保字幕區塊內部絕不會出現連續空行
        txt = re.sub(r"\n{2,}", "\n", txt.strip()) or e["text"]
        blocks.append(f"{e['idx_str']}\n{e['ts_str']}\n{txt}")
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n\n".join(blocks) + "\n\n")


def verify_srt_integrity(orig_path: str, out_path: str) -> Tuple[bool, str]:
    orig = parse_srt(orig_path)
    out = parse_srt(out_path)
    if len(orig) != len(out):
        return False, f"總則數不符：原檔 {len(orig)} 則 vs 譯檔 {len(out)} 則"

    idx_err = sum(1 for a, b in zip(orig, out) if a["idx_str"] != b["idx_str"])
    ts_err = sum(1 for a, b in zip(orig, out) if a["ts_str"] != b["ts_str"])
    untranslated = sum(1 for a, b in zip(orig, out) if a["text"].strip() == b["text"].strip() and not should_skip(a["text"]))
    en_leak = sum(1 for b in out if has_english_leak(b["text"]))

    ok = (idx_err == 0 and ts_err == 0)
    report = (
        f"索引比對：{len(orig) - idx_err}/{len(orig)} 相符 | "
        f"時間戳比對：{len(orig) - ts_err}/{len(orig)} 相符 | "
        f"未翻譯數：{untranslated} | 英文殘留：{en_leak}"
    )
    return ok, report


# ==================== 詞彙表與文字工具 ====================

def should_skip(text: str) -> bool:
    t = text.strip()
    if not t or re.match(r"^[\d\s%:.，。,!?\-\[\]()]+$", t):
        return True
    if re.search(r"https?://|www\.", t):
        return True
    return False


def is_all_caps_sdh(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


def extract_candidate_proper_nouns(entries: List[Dict], top_n: int = 25) -> List[str]:
    counts: Counter = Counter()
    for e in entries:
        body = e["text"]
        if is_all_caps_sdh(body):
            continue
        for m in re.finditer(r"(?<=[a-z,]\s)([A-Z][a-z]{2,})", body):
            w = m.group(1)
            if w not in STOP_CAPS:
                counts[w] += 1
        for m in re.finditer(r"\b([A-Z][a-z]{3,})\b", body):
            w = m.group(1)
            if w not in STOP_CAPS:
                counts[w] += 1
    return [w for w, c in counts.most_common(top_n) if c >= 3]


def load_glossary(path: Optional[str]) -> Dict[str, str]:
    if not path or not os.path.exists(path):
        return {}
    if path.endswith(".json"):
        data = json.load(open(path, "r", encoding="utf-8"))
        return {str(k).strip(): str(v).strip() for k, v in data.items() if str(k).strip() and str(v).strip()}
    glossary: Dict[str, str] = {}
    for line in open(path, "r", encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sep = "=" if "=" in line else (":" if ":" in line else "\t")
        if sep in line:
            k, v = line.split(sep, 1)
            if k.strip() and v.strip():
                glossary[k.strip()] = v.strip()
    return glossary


def save_glossary(path: str, glossary: Dict[str, str], newly_added: Optional[Dict[str, str]] = None) -> None:
    if path.endswith(".json"):
        json.dump(glossary, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    else:
        if os.path.exists(path) and newly_added:
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n# --- 自動補充本集新專有名詞 ---\n")
                for k, v in newly_added.items():
                    f.write(f"{k}={v}\n")
        else:
            with open(path, "w", encoding="utf-8") as f:
                for k, v in glossary.items():
                    f.write(f"{k}={v}\n")


def filter_glossary_for_batch(glossary: Dict[str, str], texts: List[str]) -> Dict[str, str]:
    joined = "\n".join(texts)
    matched = {}
    for k, v in glossary.items():
        # 區分大小寫（同時相容全大寫音效／說話者標籤），避免小寫普通詞如 "pay the bill" 誤觸人名 "Bill"
        if re.search(rf"\b(?:{re.escape(k)}|{re.escape(k.upper())})\b", joined):
            matched[k] = v
    return matched


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = text.replace("\\n", "\n")
    text = text.strip().strip('"').strip("'").strip("`")
    # 將批次內行內換行標記還原
    text = re.sub(r"\s*\|\|\s*", "\n", text) if "||" in text else text
    text = re.sub(r"\n{2,}", "\n", text).strip()
    if _OPENCC is not None:
        text = _OPENCC.convert(text)
    return text


def has_repetition_loop(text: str) -> bool:
    # 偵測如「嘶嘶嘶嘶嘶嘶」或「哈哈哈哈哈哈」等貪婪解碼迴圈
    return bool(re.search(r"(.)\1{4,}", text)) or bool(re.search(r"(.{2,4})\1{3,}", text))


def has_english_leak(text: str) -> bool:
    # 忽略極短 1~2 字母縮寫，偵測 3 字母以上未翻英文單字
    return bool(re.search(r"[A-Za-z]{3,}", text))


def is_suspicious_translation(orig: str, zh: str) -> Tuple[bool, str]:
    if not zh or not zh.strip():
        return True, "empty"
    if has_repetition_loop(zh):
        return True, "repetition_loop"
    if has_english_leak(zh):
        return True, "english_leak"
    if zh.strip() == orig.strip() and not should_skip(orig):
        return True, "identical_to_source"
    # 防嚴重掉字：英文超過 10 個單字，但中文譯文短於 4 個字元
    en_words = re.findall(r"[A-Za-z]+", orig)
    zh_chars = re.findall(r"[\u4e00-\u9fff]", zh)
    if len(en_words) >= 10 and len(zh_chars) < 4:
        return True, "severe_truncation"
    return False, "ok"


# ==================== Ollama 通訊 ====================

def get_ollama_models(session: requests.Session) -> List[str]:
    try:
        r = session.get(OLLAMA_TAGS_URL, timeout=5)
        r.raise_for_status()
        return [m["name"] for m in r.json().get("models", [])]
    except Exception:
        return []


def chat_ollama(
    session: requests.Session,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.15,
    repeat_penalty: float = 1.15,
) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": {
            "num_ctx": NUM_CTX,
            "temperature": temperature,
            "top_p": 0.85,
            "repeat_penalty": repeat_penalty,
        },
    }
    res = session.post(OLLAMA_CHAT_URL, json=payload, timeout=TIMEOUT)
    res.raise_for_status()
    return res.json().get("message", {}).get("content", "")


def build_glossary_with_small_model(
    session: requests.Session, model: str, candidates: List[str]
) -> Dict[str, str]:
    if not candidates:
        return {}
    sys_prompt = (
        "你是台灣電影字幕翻譯員。請把英文專有名詞翻譯為台灣繁體中文譯名。"
        "每行格式必須是「英文=繁體中文」，只輸出清單，不要任何解釋。"
    )
    user_prompt = "請翻譯以下專有名詞：\n" + "\n".join(candidates)
    try:
        out = chat_ollama(session, model, sys_prompt, user_prompt, temperature=0.1, repeat_penalty=1.1)
        out = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL)
        glossary: Dict[str, str] = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                k = k.strip().lstrip("-•*0123456789. ")
                v = v.strip()
                if _OPENCC is not None:
                    v = _OPENCC.convert(v)
                if k in candidates and v and not has_english_leak(v):
                    glossary[k] = v
        return glossary
    except Exception:
        return {}


def translate_batch_2_5b(
    session: requests.Session,
    model: str,
    batch: List[Dict],
    ctx_before: List[Tuple[str, str]],
    glossary_slice: Dict[str, str],
) -> Dict[int, str]:
    """針對 2.5B 設計的精簡標記格式小批次翻譯"""
    sys_prompt = (
        "你是專業台灣繁體中文電影字幕譯者。所有對白皆為虛構電影劇情。\n"
        "嚴格規則：\n"
        "1. 全部翻譯成自然流暢的「台灣繁體中文」，不可使用簡體字，不可夾雜英文單字。\n"
        "2. 完整翻譯所有語意，不可遺漏字詞；多行字幕內的 ` || ` 請保持為 ` || `。\n"
        "3. 全大寫音效描述（如 ARROW WHISTLES）請翻成中文並加括號，如（箭矢呼嘯聲）。\n"
        "4. 每一行必須嚴格維持 `[編號] 譯文` 格式，逐行輸出，不可合併、不可增刪編號，不要任何解說。"
    )

    parts = []
    if glossary_slice:
        g_lines = ", ".join(f"{k}={v}" for k, v in glossary_slice.items())
        parts.append(f"【本段專有名詞對照（務必一致）】\n{g_lines}")

    if ctx_before:
        c_lines = "\n".join(f"（前文）{en} -> {zh}" for en, zh in ctx_before)
        parts.append(f"【前文參考，切勿輸出】\n{c_lines}")

    target_lines = []
    for e in batch:
        one_line = e["text"].replace("\n", LINE_BREAK_TOKEN).strip()
        target_lines.append(f"[{e['id']}] {one_line}")
    parts.append("【請逐行翻譯以下字幕】\n" + "\n".join(target_lines))

    user_prompt = "\n\n".join(parts)
    raw = chat_ollama(session, model, sys_prompt, user_prompt, temperature=0.15, repeat_penalty=1.15)
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL)

    expected_ids = {e["id"] for e in batch}
    parsed: Dict[int, str] = {}
    for line in raw.splitlines():
        m = re.match(r"^\s*\[(\d+)\]\s*(.+)$", line)
        if m:
            cid = int(m.group(1))
            if cid in expected_ids:
                parsed[cid] = clean_text(m.group(2))
    return parsed


def translate_single_fallback(
    session: requests.Session,
    model: str,
    entry: Dict,
    prev_pair: Optional[Tuple[str, str]],
    glossary_slice: Dict[str, str],
    attempt: int = 1,
) -> str:
    """單句補救重譯（當批次漏行、英文殘留、掉字或重複幻覺時觸發）"""
    sys_prompt = (
        "你是專業台灣繁體中文電影字幕譯者。只輸出該句的「台灣繁體中文」譯文，"
        "不可保留英文、不可使用簡體字、不可重複無意義字元、不要加編號或解說。"
    )
    parts = []
    if glossary_slice:
        parts.append("專有名詞：" + ", ".join(f"{k}={v}" for k, v in glossary_slice.items()))
    if prev_pair:
        parts.append(f"上一句參考：{prev_pair[0]} -> {prev_pair[1]}")
    one_line = entry["text"].replace("\n", LINE_BREAK_TOKEN).strip()
    if is_all_caps_sdh(entry["text"]):
        parts.append(f"請將以下電影音效描述翻成繁體中文並加上全形括號：\n{one_line}")
    else:
        parts.append(f"請完整翻譯以下台詞為繁體中文（勿遺漏任何字詞）：\n{one_line}")

    temp = 0.15 if attempt == 1 else 0.28
    rep = 1.18 if attempt == 1 else 1.25
    raw = chat_ollama(session, model, sys_prompt, "\n".join(parts), temperature=temp, repeat_penalty=rep)
    return clean_text(raw)


# ==================== 主流程 ====================

def process_srt(
    input_path: str,
    model_name: str,
    batch_size: int = BATCH_SIZE,
    glossary_path: Optional[str] = None,
    auto_glossary: bool = True,
) -> None:
    base, ext = os.path.splitext(input_path)
    output_path = f"{base}_zh-TW.srt"
    progress_path = f"{base}.progress.json"
    default_glossary_path = f"{base}.glossary.json"

    entries = parse_srt(input_path)
    total = len(entries)
    if total == 0:
        print("[Error] 字幕檔內容為空或格式異常。")
        return

    session = requests.Session()

    # 載入進度（真正斷點續傳，並與 fast-v3-4b.py 格式互通）
    translations: Dict[str, str] = {}
    if os.path.exists(progress_path):
        try:
            translations = json.load(open(progress_path, "r", encoding="utf-8"))
            print(f"[*] 偵測到檢查點，已載入 {len(translations)}/{total} 則既有翻譯（自動續傳）。")
        except Exception:
            translations = {}

    # 載入或建立專有名詞表（支援跨集自動偵測並補充新角色／新地名，不覆蓋既有譯名）
    g_path = glossary_path or default_glossary_path
    glossary = load_glossary(g_path) if os.path.exists(g_path) else {}
    if glossary:
        print(f"[*] 已載入既有專有名詞表：{len(glossary)} 筆（{g_path}）")

    if auto_glossary:
        candidates = extract_candidate_proper_nouns(entries, top_n=25)
        existing_lower = {k.lower() for k in glossary}
        new_candidates = [w for w in candidates if w.lower() not in existing_lower]
        if new_candidates:
            action = "補充本集新出現的" if glossary else "建立"
            print(f"[*] 偵測到 {len(new_candidates)} 個未收錄高頻專有名詞，正在{action}譯名表...")
            added = build_glossary_with_small_model(session, model_name, new_candidates)
            # 絕不覆蓋既有譯名
            added = {k: v for k, v in added.items() if k.lower() not in existing_lower}
            if added:
                glossary.update(added)
                save_glossary(g_path, glossary, newly_added=added)
                preview = "、".join(f"{k}={v}" for k, v in list(added.items())[:8])
                more = f"…等共 {len(added)} 筆" if len(added) > 8 else f"（共 {len(added)} 筆）"
                print(f"[+] 已自動更新譯名表至 {g_path}：{preview}{more}")

    print(f"\n[*] 檔案：{os.path.basename(input_path)}（共 {total} 則）")
    print(f"[*] 模型：{model_name} | 批次：{batch_size} 句 + 前文 {CTX_BEFORE} 句 | num_ctx={NUM_CTX}")
    print(f"[*] OpenCC 繁體兜底：{'已啟用 (s2twp)' if _OPENCC else '未安裝（可選 pip install opencc-python-reimplemented）'}")
    print(f"[*] 輸出：{output_path}")
    print("[*] 可隨時按 Ctrl+C 安全中斷，下次執行會自動從中斷處續傳。")
    print("-" * 60)

    start_time = time.time()
    done_in_session = 0
    fallback_count = 0
    batches_done = 0

    try:
        idx = 0
        while idx < total:
            # 收集下一批尚未翻譯的字幕
            batch: List[Dict] = []
            batch_start_idx = idx
            while idx < total and len(batch) < batch_size:
                e = entries[idx]
                key = str(e["id"])
                if key not in translations:
                    if should_skip(e["text"]):
                        translations[key] = e["text"]
                    else:
                        batch.append(e)
                idx += 1

            if not batch:
                continue

            # 取得緊接在此批之前的只讀上下文
            ctx_before: List[Tuple[str, str]] = []
            for c_i in range(max(0, batch_start_idx - CTX_BEFORE), batch_start_idx):
                ce = entries[c_i]
                ckey = str(ce["id"])
                if ckey in translations:
                    ctx_before.append((
                        ce["text"].replace("\n", LINE_BREAK_TOKEN),
                        translations[ckey].replace("\n", LINE_BREAK_TOKEN),
                    ))

            g_slice = filter_glossary_for_batch(glossary, [e["text"] for e in batch])

            # 1) 執行小批次翻譯
            try:
                batch_res = translate_batch_2_5b(session, model_name, batch, ctx_before, g_slice)
            except Exception as ex:
                print(f"\n[!] 批次 #{batch[0]['id']}-#{batch[-1]['id']} 請求異常（{ex}），改用單句模式補翻...")
                batch_res = {}

            # 2) 逐句校驗 + 異常單句自動補救
            prev_pair = ctx_before[-1] if ctx_before else None
            for e in batch:
                cid = e["id"]
                zh = batch_res.get(cid, "")
                bad, reason = is_suspicious_translation(e["text"], zh)

                if bad:
                    fallback_count += 1
                    item_g = filter_glossary_for_batch(glossary, [e["text"]])
                    best_zh = zh
                    for attempt in (1, 2):
                        try:
                            cand = translate_single_fallback(session, model_name, e, prev_pair, item_g, attempt)
                            cand_bad, _ = is_suspicious_translation(e["text"], cand)
                            best_zh = cand or best_zh
                            if not cand_bad:
                                break
                        except Exception:
                            continue
                    zh = best_zh if best_zh else e["text"]

                translations[str(cid)] = zh
                prev_pair = (e["text"].replace("\n", LINE_BREAK_TOKEN), zh.replace("\n", LINE_BREAK_TOKEN))
                done_in_session += 1

            # 3) 立即儲存檢查點
            json.dump(translations, open(progress_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
            batches_done += 1
            if batches_done % SAVE_SRT_EVERY == 0 or idx >= total:
                write_srt(entries, translations, output_path)

            elapsed = max(0.1, time.time() - start_time)
            speed = done_in_session / elapsed
            done_total = len(translations)
            eta = (total - done_total) / speed if speed > 0 else 0
            print(
                f"\r    進度：[{done_total}/{total}] {done_total/total*100:5.1f}% | "
                f"速率：{speed:.2f} 句/秒 | 預估剩餘：{eta/60:.1f} 分 | 單句補救：{fallback_count}",
                end="",
            )
            sys.stdout.flush()

    except KeyboardInterrupt:
        print("\n\n[!] 偵測到 Ctrl+C，正在儲存進度與目前譯檔...")
        json.dump(translations, open(progress_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        write_srt(entries, translations, output_path)
        print(f"[OK] 已安全儲存（{len(translations)}/{total} 則）：{output_path}")
        print(f"[OK] 檢查點檔：{progress_path}（下次執行將自動續傳）")
        sys.exit(0)

    write_srt(entries, translations, output_path)
    ok, report = verify_srt_integrity(input_path, output_path)
    print(f"\n\n[{'OK' if ok else 'WARN'}] 翻譯完成！輸出檔案：{output_path}")
    print(f"[驗證] {report}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Ollama 2.5B 輕量高準度繁體中文字幕翻譯器")
    parser.add_argument("-i", "--input", help="輸入 SRT 檔案路徑")
    parser.add_argument("-m", "--model", help="Ollama 模型名稱")
    parser.add_argument("-b", "--batch-size", type=int, default=BATCH_SIZE, help=f"每批句數（預設 {BATCH_SIZE}）")
    parser.add_argument("-g", "--glossary", help="自訂專有名詞表路徑（.json 或 .txt）")
    parser.add_argument("--no-auto-glossary", action="store_true", help="停用自動專有名詞表建立")
    parser.add_argument("--verify-only", help="僅驗證指定譯檔與 --input 原檔之索引與時間戳")
    args = parser.parse_args()

    if args.verify_only and args.input:
        ok, report = verify_srt_integrity(args.input, args.verify_only)
        print(f"[{'PASS' if ok else 'FAIL'}] {report}")
        sys.exit(0 if ok else 1)

    session = requests.Session()
    model_name = args.model
    if not model_name:
        models = get_ollama_models(session)
        print("\n" + "=" * 60 + "\n  fast-v3-2.5b — 2.5B/3B 小模型專用（小批次+防掉字+斷點續傳）\n" + "=" * 60)
        if not models:
            model_name = input("無法讀取 Ollama 清單，請手動輸入模型名稱: ").strip()
        else:
            print("可用模型清單：")
            for idx, m in enumerate(models, 1):
                print(f"  [{idx}] {m}")
            choice = input(f"\n請選擇模型 (1-{len(models)}) [1]: ").strip()
            model_name = models[int(choice) - 1] if choice.isdigit() and 1 <= int(choice) <= len(models) else models[0]

    target_path = args.input or input("\n輸入 SRT 檔案路徑: ").strip().strip('"').strip("'")
    if not os.path.exists(target_path):
        print(f"[Error] 找不到檔案：{target_path}")
        sys.exit(1)

    process_srt(
        input_path=target_path,
        model_name=model_name,
        batch_size=args.batch_size,
        glossary_path=args.glossary,
        auto_glossary=not args.no_auto_glossary,
    )


if __name__ == "__main__":
    main()

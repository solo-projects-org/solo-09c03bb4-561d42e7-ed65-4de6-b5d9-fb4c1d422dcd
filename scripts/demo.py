#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对开旧报页缝服务 · 端到端演示（仅使用 Python 标准库）。

演示剧情（与 scripts/demo.sh 的 curl 请求一一对应）：
  阶段 0  健康检查
  阶段 1  登记原图尺寸(2400x1800)与初始竖直页缝 1200
  阶段 2  登记初次裁页版号 cv-init（缝 1200），回传【左页】初次 OCR，
          其中刻意放入：干净框 A、跨越新缝的旧框 C、落入新缝右侧窄条的旧左框 B
  阶段 3  档案员改缝 1200 -> 1180（每张图仅一次；再改一次预期 409）
  阶段 4  【一页复扫】：新裁版 cv-rescan-left（缝 1180）回传左页整页文字与框，
          查询时整页替换初次左页
  阶段 5  【旧结果迟到】：初次裁版 cv-init 的【右页】OCR 在改缝、左页复扫之后才到达
  阶段 6  查询现行两页：核对复扫整页替换、迟到旧框的还原→归页→换算、
          跨缝旧框 C 单列 pending_reocr、覆盖状态 left=True/right=False
  阶段 7  附加：空复扫（空文本+空框）也算有效复扫（第二张图）
  阶段 8  补齐右页复扫后，两页到齐，跨缝队列清空（resolved）
  阶段 9【按图验收·复扫前】登记验收图，改缝后逐区验收：
          下界只算现行两页有字框，上界再计入待重识别有字框
          → R2 跨缝区「待复扫」，R3/R4「漏扫」，整体不可发布（409）
  阶段 10【复扫后验收】左页复扫后 R1/R2 通过，右页仍缺 → 仍不可发布
         右页复扫后全部通过 → 发布两页与验收结果（201）
  阶段 11【发布查询】GET published-pages 返回上次成功发布的完整结果
  阶段 12【验收数据已变】复扫重传后旧指纹发布 → 409 ACCEPTANCE_STALE；
          全文库仍按图查到阶段 10 的发布结果

用法：
  python scripts/demo.py                # 默认 http://127.0.0.1:8000
  BASE_URL=http://host:8000 python scripts/demo.py
  docker compose --profile demo up --build demo   # 容器内运行（BASE_URL 已指向 api）

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
RUN_ID = time.strftime("%m%d%H%M%S") + "-" + str(os.getpid())

IMG = f"demo-spread-{RUN_ID}"
IMG2 = f"demo-empty-{RUN_ID}"
IMG3 = f"demo-accept-{RUN_ID}"
CV_INIT = f"cv-init-{RUN_ID}"
CV_RES_L = f"cv-rescan-left-{RUN_ID}"
CV_RES_R = f"cv-rescan-right-{RUN_ID}"
CV_ACC_INIT = f"cv-acc-init-{RUN_ID}"
CV_ACC_RES_L = f"cv-acc-rescan-left-{RUN_ID}"
CV_ACC_RES_R = f"cv-acc-rescan-right-{RUN_ID}"

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        raise AssertionError(f"断言失败：{label}")
    PASS += 1
    print(f"    ✅ {label}")


def call(method: str, path: str, body: dict | None = None, expect: int | None = None):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    print(f"\n── $ {method} {path}")
    if body is not None:
        print("   请求体: " + json.dumps(body, ensure_ascii=False))
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read().decode("utf-8")
    try:
        payload = json.loads(raw) if raw.strip() else None
    except json.JSONDecodeError:
        payload = raw
    print(f"   HTTP {status} 响应:")
    if isinstance(payload, (dict, list)):
        print(json.dumps(payload, ensure_ascii=False, indent=2)
              if len(json.dumps(payload, ensure_ascii=False)) < 4000
              else json.dumps(payload, ensure_ascii=False, indent=2)[:4000] + "\n   ...(截断)")
    else:
        print("   " + str(payload))
    if expect is not None:
        check(status == expect, f"{method} {path} 期望 HTTP {expect}，实际 {status}")
    return status, payload


def box(text: str, x1: int, y1: int, x2: int, y2: int, seq: int | None = None) -> dict:
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def main() -> int:
    print("=" * 78)
    print(f"对开旧报页缝服务演示  BASE_URL={BASE}  RUN_ID={RUN_ID}")
    print("=" * 78)

    # 阶段 0：健康检查
    call("GET", "/healthz", expect=200)

    # 阶段 1：登记原图尺寸与初始页缝
    call("POST", "/api/images", {
        "image_id": IMG, "width": 2400, "height": 1800, "seam_x": 1200,
        "title": "1932-05-01 对开旧报（演示）",
    }, expect=201)

    # 阶段 2：初次裁版 + 左页初次 OCR（含跨缝/窄条框）
    call("POST", "/api/crop-versions", {
        "crop_version": CV_INIT, "image_id": IMG, "seam_x": 1200,
        "kind": "initial", "label": "档案员改缝前的初次裁页版",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_INIT, "side": "left",
        "text": "初次OCR·左页整版文字（旧缝 1200 裁切）",
        "boxes": [
            box("左栏头条", 100, 200, 420, 260, 0),
            box("跨缝标题", 1160, 500, 1200, 560, 1),   # 还原后 [1160,1200] 跨新缝 1180
            box("缝右窄栏", 1185, 700, 1198, 740, 2),  # 旧左框，实际落入新缝右侧
        ],
    }, expect=201)

    # 阶段 3：改缝（一次）+ 第二次被拒
    print("\n【阶段 3】档案员把竖直页缝从 1200 改到 1180（向左修正 20px）")
    _, seam_resp = call("POST", f"/api/images/{IMG}/seam", {
        "seam_x": 1180, "reason": "档案员复核对开中缝，原缝偏右 20 像素",
    }, expect=200)
    check(seam_resp["seam_change"]["from_seam_x"] == 1200, "改缝记录 from=1200")
    check(seam_resp["seam_change"]["to_seam_x"] == 1180, "改缝记录 to=1180")
    _, bad = call("POST", f"/api/images/{IMG}/seam", {"seam_x": 1190}, expect=409)
    check(bad["error"]["code"] == "SEAM_CHANGE_ALREADY_USED", "第二次改缝返回 409 且错误码正确")

    # 阶段 4：一页复扫（左页），新裁版按新缝 1180
    print("\n【阶段 4】复扫回传：仅左页收到新缝裁版的整页复扫结果")
    call("POST", "/api/crop-versions", {
        "crop_version": CV_RES_L, "image_id": IMG, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    _, rescan_resp = call("POST", "/api/ocr-results", {
        "crop_version": CV_RES_L, "side": "left",
        "text": "复扫·左页整版文字（按新缝 1180 重新裁切识别）\n新左页标题",
        "boxes": [
            box("新左页标题", 80, 120, 600, 190, 0),
            box("新左页正文", 80, 220, 1100, 400, 1),
        ],
    }, expect=201)
    check(rescan_resp["box_count"] == 2, "左页复扫留存 2 个框")

    # 阶段 5：旧结果迟到（初次右页在此时才回传）
    print("\n【阶段 5】迟到的旧结果：初次裁版 cv-init 的右页 OCR 晚到")
    _, late = call("POST", "/api/ocr-results", {
        "crop_version": CV_INIT, "side": "right",
        "text": "初次OCR·右页整版文字（迟到回传）",
        "boxes": [box("右页正文", 50, 300, 300, 360, 0)],
    }, expect=201)
    check(late["crop_seam_x"] == 1200 and late["box_count"] == 1, "迟到旧右页已按旧缝几何留存")

    # 阶段 6：查询现行两页并核对全部关键规则
    print("\n【阶段 6】查询现行两页 GET /api/images/{id}/current-pages")
    _, view = call("GET", f"/api/images/{IMG}/current-pages", expect=200)

    check(view["image"]["seam_x"] == 1180, "现行缝 = 1180")
    check(view["rescan_coverage"] == {
        "left": True, "right": False, "both": False, "missing_sides": ["right"]},
        "复扫覆盖：仅左页到齐")

    left = view["pages"]["left"]
    check(left["status"] == "rescanned", "左页状态 = rescanned（复扫整页替换）")
    check(left["whole_page_replaced"] is True, "左页标记整页替换")
    check(left["crop_version"] == CV_RES_L, "左页取自复扫裁版")
    check([b["text"] for b in left["boxes"]] == ["新左页标题", "新左页正文"],
          "左页框完全来自复扫，初次框未混入")
    check(all(b["text"] not in ("左栏头条", "跨缝标题", "缝右窄栏") for b in left["boxes"]),
          "初次左页旧框已被整页替换掉")
    check((left["boxes"][0]["x1"], left["boxes"][0]["x2"]) == (80, 600),
          "复扫框坐标保持现行左页页内坐标")

    right = view["pages"]["right"]
    check(right["status"] == "initial_remapped", "右页状态 = initial_remapped（沿用初次框）")
    check(right["rescan_received"] is False, "右页尚未收到复扫")
    rby = {b["text"]: b for b in right["boxes"]}
    d = rby["右页正文"]
    check((d["x1"], d["y1"], d["x2"], d["y2"]) == (70, 300, 320, 360),
          "迟到旧右框换算：页内(50..300)+旧缝1200还原→原图(1250..1500)−新缝1180=(70..320)")
    check(d["restored_original_box"] == {"x1": 1250, "y1": 300, "x2": 1500, "y2": 360},
          "该框还原后的原图坐标正确")
    b = rby["缝右窄栏"]
    check((b["x1"], b["x2"]) == (5, 18),
          "旧左页窄条框按现行缝归到右页：1185−1180=5、1198−1180=18")
    check(b["provenance"]["source_side"] == "left", "窄条框来源是旧左页（跨页归页证据）")
    check([x["text"] for x in right["boxes"]] == ["右页正文", "缝右窄栏"],
          "右页框按阅读顺序排列")

    check(view["reocr_status"] == "waiting_for_rescan", "待重识别状态 = waiting_for_rescan")
    check(view["cross_seam_old_box_count"] == 1, "跨缝旧框计数 = 1")
    pend = view["pending_reocr"]
    check(len(pend) == 1 and pend[0]["text"] == "跨缝标题", "pending_reocr 单列了跨缝旧框『跨缝标题』")
    check(pend[0]["restored_original_box"] == {"x1": 1160, "y1": 500, "x2": 1200, "y2": 560},
          "跨缝框以原图坐标单列")
    check(pend[0]["source"]["crop_version"] == CV_INIT, "跨缝框保留裁版来源")

    # 一次查询同一快照：重复查询在无写入时 state_version 不变
    _, view2 = call("GET", f"/api/images/{IMG}/current-pages", expect=200)
    check(view2["state_version"] == view["state_version"], "两次查询共用同一已提交状态版本")

    # 阶段 7：空复扫也算（第二张图，最小剧情）
    print("\n【阶段 7】附加验证：空结果复扫（text='' 且 boxes=[]）同样标记复扫到齐")
    call("POST", "/api/images", {
        "image_id": IMG2, "width": 1000, "height": 800, "seam_x": 500}, expect=201)
    call("POST", f"/api/images/{IMG2}/seam", {"seam_x": 490}, expect=200)
    call("POST", "/api/ocr-results", {
        "crop_version": f"cv-empty-{RUN_ID}", "side": "left",
        "text": "", "boxes": [], "image_id": IMG2, "crop_seam_x": 490, "kind": "rescan",
    }, expect=201)
    _, ev = call("GET", f"/api/images/{IMG2}/current-pages", expect=200)
    check(ev["rescan_coverage"]["left"] is True, "空复扫使左页覆盖 = true")
    check(ev["pages"]["left"]["status"] == "rescanned_empty", "左页状态 = rescanned_empty")
    check(ev["pages"]["left"]["boxes"] == [], "空复扫整页替换为空框")

    # 阶段 8：补齐主图右页复扫 -> 队列清空
    print("\n【阶段 8】补齐主图右页复扫，验证两页到齐后跨缝队列清空")
    call("POST", "/api/crop-versions", {
        "crop_version": CV_RES_R, "image_id": IMG, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_RES_R, "side": "right",
        "text": "复扫·右页整版文字（按新缝 1180 重新裁切识别）",
        "boxes": [box("新右页标题", 40, 100, 900, 170, 0)],
    }, expect=201)
    _, done = call("GET", f"/api/images/{IMG}/current-pages", expect=200)
    check(done["rescan_coverage"]["both"] is True, "两页复扫均到齐")
    check(done["reocr_status"] == "resolved", "待重识别状态 = resolved")
    check(done["pending_reocr"] == [], "pending_reocr 已清空")
    check(done["cross_seam_old_box_count"] == 1, "跨缝旧框审计计数仍保留为 1")
    check(done["pages"]["right"]["status"] == "rescanned", "右页已由复扫整页替换")

    # ===================== 按图验收与发布 =====================
    # 验收图：原图 2400×1800，初始缝 1200，档案员改为 1180；
    # 初次左页含一个跨越新缝的旧框「跨缝标题」，首次验收时它只能进上界。
    print("\n" + "=" * 78)
    print("【阶段 9】按图验收（复扫前）：下界=现行两页有字框；上界=再计入待重识别有字框")
    print("=" * 78)
    call("POST", "/api/images", {
        "image_id": IMG3, "width": 2400, "height": 1800, "seam_x": 1200,
        "title": "验收演示对开旧报",
    }, expect=201)
    call("POST", "/api/crop-versions", {
        "crop_version": CV_ACC_INIT, "image_id": IMG3, "seam_x": 1200,
        "kind": "initial",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_ACC_INIT, "side": "left",
        "text": "初次OCR·左页（验收前）",
        "boxes": [
            box("左栏头条", 100, 200, 420, 260, 0),
            box("跨缝标题", 1160, 500, 1200, 560, 1),   # 跨越新缝 1180 → 待重识别
        ],
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_ACC_INIT, "side": "right",
        "text": "初次OCR·右页（验收前）",
        "boxes": [box("右页正文", 50, 300, 300, 360, 0)],
    }, expect=201)
    call("POST", f"/api/images/{IMG3}/seam", {
        "seam_x": 1180, "reason": "验收图改缝",
    }, expect=200)

    # 四个印刷区（原图像素矩形 + 最低覆盖率）
    regions = [
        {"region_id": "R1-左页头条区", "x1": 80, "y1": 180, "x2": 440, "y2": 280,
         "min_coverage": 0.5},
        {"region_id": "R2-跨缝标题区", "x1": 1140, "y1": 440, "x2": 1220, "y2": 580,
         "min_coverage": 0.2},
        {"region_id": "R3-右页正文区", "x1": 1200, "y1": 260, "x2": 1900, "y2": 420,
         "min_coverage": 0.3},
        {"region_id": "R4-右页下栏区", "x1": 1600, "y1": 1000, "x2": 1800, "y2": 1200,
         "min_coverage": 0.5},
    ]
    _, acc_before = call("POST", f"/api/images/{IMG3}/region-acceptance",
                         {"regions": regions}, expect=200)
    by_id = {r["region_id"]: r for r in acc_before["regions"]}
    # R2 跨缝区：现行有字框为 0；计入待重识别的「跨缝标题」后上界 0.214…
    check(by_id["R2-跨缝标题区"]["lower_coverage"] == 0,
          "R2 下界覆盖率 0（跨缝旧框不属于现行两页）")
    check(by_id["R2-跨缝标题区"]["upper_coverage"] == 0.214286,
          "R2 上界覆盖率 0.214286（计入待重识别有字框后）")
    check(by_id["R2-跨缝标题区"]["verdict"] == "pending_rescan"
          and by_id["R2-跨缝标题区"]["verdict_cn"] == "待复扫",
          "R2 判定 = 待复扫（下界不足、上界也不足）")
    check(by_id["R2-跨缝标题区"]["lower_area"] == 0
          and by_id["R2-跨缝标题区"]["upper_area"] == 2400,
          "R2 上界面积=待重识别框落区内的 40×60=2400")
    check(by_id["R1-左页头条区"]["verdict"] == "pass",
          "R1 下界 0.5333 ≥ 0.5 → 通过")
    check(by_id["R3-右页正文区"]["verdict"] == "missing_scan",
          "R3 下界 0.134、上界 0.134 < 0.3 → 漏扫")
    check(by_id["R4-右页下栏区"]["verdict"] == "missing_scan",
          "R4 无任何有字框 → 漏扫")
    check(acc_before["overall_verdict"] == "missing_scan"
          and acc_before["all_passed"] is False, "整体判定 = 漏扫，不可发布")
    check(acc_before["counts"] == {"pass": 1, "pending_rescan": 1, "missing_scan": 2},
          "验收计数：通过1/待复扫1/漏扫2")
    _, list_after_accept = call("GET", "/api/images", expect=200)
    check(acc_before["state_version"] == list_after_accept["state_version"],
          "验收为只读操作，不推进 state_version")
    _, rejected = call("POST", f"/api/images/{IMG3}/publish", {
        "regions": regions,
        "acceptance_fingerprint": acc_before["acceptance_fingerprint"],
    }, expect=409)
    check(rejected["error"]["code"] == "ACCEPTANCE_NOT_PASSED",
          "验收未过 → 发布 409 ACCEPTANCE_NOT_PASSED")
    call("GET", f"/api/images/{IMG3}/published-pages", expect=404)

    print("\n【阶段 10】复扫前后验收：左页复扫后 R1/R2 转通过；右页复扫后全部通过并发布")
    call("POST", "/api/crop-versions", {
        "crop_version": CV_ACC_RES_L, "image_id": IMG3, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_ACC_RES_L, "side": "left",
        "text": "复扫·左页（按新缝 1180）",
        "boxes": [
            box("新左页正文", 80, 190, 1120, 280, 0),
            box("新左页标题", 1100, 440, 1160, 580, 1),
        ],
    }, expect=201)
    _, acc_left = call("POST", f"/api/images/{IMG3}/region-acceptance",
                       {"regions": regions}, expect=200)
    by_id = {r["region_id"]: r for r in acc_left["regions"]}
    check(by_id["R1-左页头条区"]["lower_coverage"] == 0.9
          and by_id["R1-左页头条区"]["verdict"] == "pass",
          "左页复扫后 R1 下界升到 0.9 → 通过")
    check(by_id["R2-跨缝标题区"]["verdict"] == "pass",
          "左页复扫后 R2 由复扫框直接覆盖 0.25 → 通过（无需再用上界）")
    check(by_id["R3-右页正文区"]["verdict"] == "missing_scan"
          and by_id["R4-右页下栏区"]["verdict"] == "missing_scan",
          "右页尚未复扫：R3/R4 仍漏扫")
    check(acc_left["overall_verdict"] == "missing_scan",
          "仅一页复扫：整体仍不通过，不可发布")

    call("POST", "/api/crop-versions", {
        "crop_version": CV_ACC_RES_R, "image_id": IMG3, "seam_x": 1180, "kind": "rescan",
    }, expect=201)
    call("POST", "/api/ocr-results", {
        "crop_version": CV_ACC_RES_R, "side": "right",
        "text": "复扫·右页（按新缝 1180）",
        "boxes": [
            box("新右页正文", 40, 300, 900, 400, 0),
            box("新右页下栏", 420, 1000, 600, 1200, 1),
        ],
    }, expect=201)
    _, acc_ok = call("POST", f"/api/images/{IMG3}/region-acceptance",
                     {"regions": regions}, expect=200)
    check(acc_ok["overall_verdict"] == "pass" and acc_ok["all_passed"] is True,
          "两页复扫到齐：全部验收区通过")
    check(acc_ok["counts"] == {"pass": 4, "pending_rescan": 0, "missing_scan": 0},
          "验收计数：4 区全部通过")
    check(acc_ok["reocr_status"] == "resolved", "待重识别队列已清空（resolved）")
    check(acc_ok["regions"][1]["upper_coverage"] == 0.25,
          "R2 上界随待重识别队列清空而回落，与下界相同（0.25）")

    _, pub = call("POST", f"/api/images/{IMG3}/publish", {
        "regions": regions,
        "acceptance_fingerprint": acc_ok["acceptance_fingerprint"],
    }, expect=201)
    check(pub["overall_verdict"] == "pass" and pub["counts"]["pass"] == 4,
          "全部区通过 → 发布成功，验收结果一并落库")
    check(pub["acceptance_state_version"] == acc_ok["state_version"]
          and pub["state_version"] == acc_ok["state_version"] + 1,
          "发布基于验收时的状态版本，且发布后版本 +1")

    print("\n【阶段 11】全文库按图查询上次发布结果")
    _, published = call("GET", f"/api/images/{IMG3}/published-pages", expect=200)
    p = published["publication"]
    check(p["publication_id"] == pub["publication_id"], "查询到刚发布的那一版")
    check(p["acceptance_fingerprint"] == acc_ok["acceptance_fingerprint"],
          "发布留存了验收指纹")
    check(len(p["regions"]) == 4
          and [r["verdict_cn"] for r in p["regions"]] == ["通过"] * 4,
          "发布留存了 4 个验收区的上下界与判定")
    check(p["pages"]["left"]["text"].startswith("复扫·左页")
          and p["pages"]["right"]["text"].startswith("复扫·右页"),
          "发布的左/右两页来自现行复扫结果")
    check((p["pages"]["left"]["boxes"][1]["x1"],
           p["pages"]["left"]["boxes"][1]["y1"],
           p["pages"]["left"]["boxes"][1]["x2"],
           p["pages"]["left"]["boxes"][1]["y2"]) == (1100, 440, 1160, 580),
          "发布页面保留页内坐标与框文字")

    print("\n【阶段 12】验收后数据被替换：旧指纹发布 → 409；已发布结果不受影响")
    # 右页复扫重传（整页替换）：同一裁版版号+右页，正文框移出验收区
    call("POST", "/api/ocr-results", {
        "crop_version": CV_ACC_RES_R, "side": "right",
        "text": "复扫·右页（误重传的空版）",
        "boxes": [box("误重传框", 40, 600, 900, 700, 0)],
    }, expect=201)
    _, stale = call("POST", f"/api/images/{IMG3}/publish", {
        "regions": regions,
        "acceptance_fingerprint": acc_ok["acceptance_fingerprint"],
    }, expect=409)
    check(stale["error"]["code"] == "ACCEPTANCE_STALE",
          "验收后 OCR 数据已变 → 409 ACCEPTANCE_STALE（拒绝发布）")
    _, acc_bad = call("POST", f"/api/images/{IMG3}/region-acceptance",
                      {"regions": regions}, expect=200)
    check(acc_bad["overall_verdict"] == "missing_scan",
          "重传后重新验收：R3/R4 变为漏扫")
    _, rejected2 = call("POST", f"/api/images/{IMG3}/publish", {
        "regions": regions,
        "acceptance_fingerprint": acc_bad["acceptance_fingerprint"],
    }, expect=409)
    check(rejected2["error"]["code"] == "ACCEPTANCE_NOT_PASSED",
          "重算验收未通过 → 发布 409 ACCEPTANCE_NOT_PASSED")
    _, still = call("GET", f"/api/images/{IMG3}/published-pages", expect=200)
    sp = still["publication"]
    check(sp["publication_id"] == pub["publication_id"],
          "两次发布失败均未写入：仍返回上一次发布 ID")
    check(sp["published_state_version"] == pub["state_version"],
          "发布失败不推进已发布版本")
    check(sp["pages"]["right"]["text"] == "复扫·右页（按新缝 1180）",
          "全文库仍按图查到上次发布的两页结果")

    print("\n" + "=" * 78)
    print(f"🎉 演示全部通过：{PASS} 项断言成功。")
    print(f"   演示原图：{IMG}（可在 http://localhost:8000/docs 查看接口，")
    print(f"   或 GET /api/images/{IMG}/current-pages 复查最终状态）")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as exc:
        print(f"\n无法连接 {BASE}：{exc}\n请先启动服务：docker compose up --build 或 "
              f"/tmp/venv/bin/uvicorn app.main:app --port 8000", file=sys.stderr)
        sys.exit(2)
    except AssertionError as exc:
        print(f"\n❌ 演示断言失败：{exc}", file=sys.stderr)
        sys.exit(1)

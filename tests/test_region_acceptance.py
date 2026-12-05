"""按图验收（有字框覆盖上下界）与发布/已发布结果查询的规则测试。"""

from __future__ import annotations

import pytest

from app import service


IMG = "accept-img"


def _accept(client, iid, regions):
    return client.post(f"/api/images/{iid}/region-acceptance", json={"regions": regions})


def _publish(client, iid, regions, fingerprint=None):
    body = {"regions": regions}
    if fingerprint is not None:
        body["acceptance_fingerprint"] = fingerprint
    return client.post(f"/api/images/{iid}/publish", json=body)


def _region(rid, x1, y1, x2, y2, min_cov):
    return {"region_id": rid, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "min_coverage": min_cov}


def _box(text, x1, y1, x2, y2, seq=None):
    d = {"text": text, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
    if seq is not None:
        d["seq"] = seq
    return d


def test_union_area_counts_overlap_once():
    region = {"x1": 0, "y1": 0, "x2": 400, "y2": 200}
    boxes = [
        {"x1": 0, "y1": 0, "x2": 200, "y2": 100},
        {"x1": 150, "y1": 50, "x2": 300, "y2": 150},
    ]
    # 20000 + 15000 - 重叠(50×50=2500) = 32500，而非简单相加 35000。
    assert service._union_area(boxes, region) == 32500
    # 完全包含在另一框内不重复计。
    assert service._union_area(
        [{"x1": 0, "y1": 0, "x2": 200, "y2": 100},
         {"x1": 50, "y1": 20, "x2": 100, "y2": 60}],
        region,
    ) == 20000
    # 框部分落在区外时先裁剪再计面积。
    assert service._union_area(
        [{"x1": 380, "y1": 180, "x2": 500, "y2": 300}], region
    ) == 20 * 20
    # 无交集为 0。
    assert service._union_area(
        [{"x1": 900, "y1": 900, "x2": 999, "y2": 999}], region
    ) == 0


def test_acceptance_bounds_overlap_and_text_only(client):
    iid = "acc-overlap"
    assert client.post("/api/images", json={
        "image_id": iid, "width": 1000, "height": 800, "seam_x": 500,
    }).status_code == 201
    assert client.post("/api/crop-versions", json={
        "crop_version": "cv-acc", "image_id": iid, "seam_x": 500, "kind": "initial",
    }).status_code == 201
    assert client.post("/api/ocr-results", json={
        "crop_version": "cv-acc", "side": "left", "text": "左页",
        "boxes": [
            _box("甲", 0, 0, 200, 100, 0),
            _box("乙", 150, 50, 300, 150, 1),      # 与甲重叠
            _box("", 350, 150, 390, 190, 2),      # 空文字：不算“有字框”
        ],
    }).status_code == 201
    assert client.post("/api/ocr-results", json={
        "crop_version": "cv-acc", "side": "right", "text": "右页",
        "boxes": [_box("丙", 0, 100, 100, 200, 0)],
    }).status_code == 201

    before = client.get("/api/images").json()["state_version"]
    r = _accept(client, iid, [
        _region("r1", 0, 0, 400, 200, 0.4),
        _region("r2", 500, 100, 600, 200, 0.8),
        _region("r3", 700, 300, 900, 700, 0.5),
    ])
    assert r.status_code == 200, r.text
    body = r.json()
    # 验收是只读操作，不推进状态版本。
    assert body["state_version"] == before
    assert client.get("/api/images").json()["state_version"] == before

    by_id = {x["region_id"]: x for x in body["regions"]}
    r1 = by_id["r1"]
    assert r1["region_area"] == 80000
    assert r1["lower_area"] == 32500                 # 重叠只计一次，空文字框不计
    assert r1["upper_area"] == 32500
    assert r1["lower_coverage"] == pytest.approx(0.40625)
    assert r1["verdict"] == "pass" and r1["verdict_cn"] == "通过"

    r2 = by_id["r2"]
    assert r2["lower_coverage"] == 1.0 and r2["upper_coverage"] == 1.0
    assert r2["verdict"] == "pass"

    r3 = by_id["r3"]
    assert r3["lower_area"] == 0 and r3["upper_area"] == 0
    assert r3["verdict"] == "missing_scan" and r3["verdict_cn"] == "漏扫"

    assert body["overall_verdict"] == "missing_scan"
    assert body["all_passed"] is False
    assert body["counts"] == {"pass": 2, "pending_rescan": 0, "missing_scan": 1}
    assert body["rescan_coverage"]["both"] is False
    assert len(body["acceptance_fingerprint"]) == 64


def test_upper_bound_uses_pending_reocr_until_both_rescans(client):
    iid = "acc-pending"
    client.post("/api/images", json={
        "image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
    client.post("/api/crop-versions", json={
        "crop_version": "cv-init", "image_id": iid, "seam_x": 500, "kind": "initial"})
    client.post("/api/ocr-results", json={
        "crop_version": "cv-init", "side": "left", "text": "初次左页",
        "boxes": [
            _box("左文", 0, 0, 100, 100, 0),
            _box("跨缝", 460, 200, 500, 300, 1),   # 新缝 490：严格跨越 → 待重识别
        ],
    })
    client.post("/api/ocr-results", json={
        "crop_version": "cv-init", "side": "right", "text": "初次右页",
        "boxes": [_box("右文", 50, 300, 300, 360, 0)],
    })
    assert client.post(f"/api/images/{iid}/seam", json={"seam_x": 490}).status_code == 200

    regions = [
        _region("cross", 400, 180, 520, 320, 0.2),   # 仅待重识别框能覆盖一部分
        _region("left", 0, 0, 200, 200, 0.2),
        _region("right", 500, 250, 850, 400, 0.25),
    ]
    body = _accept(client, iid, regions).json()
    by_id = {x["region_id"]: x for x in body["regions"]}
    # 跨缝区：现行有字框覆盖 0；计入待重识别框后上界 40×100 / 16800。
    assert by_id["cross"]["lower_area"] == 0
    assert by_id["cross"]["upper_area"] == 4000
    assert by_id["cross"]["upper_coverage"] == pytest.approx(0.238095)
    assert by_id["cross"]["verdict"] == "pending_rescan"
    assert by_id["cross"]["verdict_cn"] == "待复扫"
    assert by_id["left"]["verdict"] == "pass"
    assert by_id["right"]["verdict"] == "pass"
    assert body["overall_verdict"] == "pending_rescan"
    assert body["reocr_status"] == "waiting_for_rescan"

    # 仅左页复扫：队列仍在，右页仍沿用旧框，跨缝区仍为待复扫。
    client.post("/api/crop-versions", json={
        "crop_version": "cv-res-left", "image_id": iid, "seam_x": 490, "kind": "rescan"})
    client.post("/api/ocr-results", json={
        "crop_version": "cv-res-left", "side": "left", "text": "复扫左页",
        "boxes": [_box("新左文", 0, 0, 100, 100, 0)],
    })
    one = _accept(client, iid, regions).json()
    assert next(x for x in one["regions"] if x["region_id"] == "cross")["verdict"] == "pending_rescan"

    # 两页复扫到齐：待重识别队列清空，跨缝区上界回落为 0 → 漏扫。
    client.post("/api/crop-versions", json={
        "crop_version": "cv-res-right", "image_id": iid, "seam_x": 490, "kind": "rescan"})
    client.post("/api/ocr-results", json={
        "crop_version": "cv-res-right", "side": "right", "text": "", "boxes": [],
    })
    done = _accept(client, iid, regions).json()
    by_id = {x["region_id"]: x for x in done["regions"]}
    assert done["reocr_status"] == "resolved"
    assert by_id["cross"]["lower_area"] == 0 and by_id["cross"]["upper_area"] == 0
    assert by_id["cross"]["verdict"] == "missing_scan"
    assert done["overall_verdict"] == "missing_scan"


def test_region_validation_and_unknown_image(client):
    client.post("/api/images", json={
        "image_id": "acc-val", "width": 1000, "height": 800, "seam_x": 500})
    assert _accept(client, "no-such-image", [
        _region("r", 0, 0, 10, 10, 0.5)]).status_code == 404
    # 超出原图
    r = _accept(client, "acc-val", [_region("r", 0, 0, 1001, 10, 0.5)])
    assert r.status_code == 422 and r.json()["error"]["code"] == "REGION_OUT_OF_IMAGE"
    # 编号重复
    r = _accept(client, "acc-val", [
        _region("r", 0, 0, 10, 10, 0.5), _region("r", 20, 20, 30, 30, 0.5)])
    assert r.status_code == 422 and r.json()["error"]["code"] == "REGION_DUPLICATE_ID"
    # 空列表 / 非法覆盖率 / 反向矩形都由 Pydantic 拒绝
    assert _accept(client, "acc-val", []).status_code == 422
    assert _accept(client, "acc-val", [_region("r", 0, 0, 10, 10, 0)]).status_code == 422
    assert _accept(client, "acc-val", [_region("r", 10, 10, 5, 5, 0.5)]).status_code == 422


def _setup_publish_image(client, iid="pub-img"):
    client.post("/api/images", json={
        "image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
    client.post("/api/crop-versions", json={
        "crop_version": f"{iid}-init", "image_id": iid, "seam_x": 500, "kind": "initial"})
    client.post("/api/ocr-results", json={
        "crop_version": f"{iid}-init", "side": "left", "text": "初次左页",
        "boxes": [_box("左文", 0, 0, 100, 100, 0)]})
    client.post("/api/ocr-results", json={
        "crop_version": f"{iid}-init", "side": "right", "text": "初次右页",
        "boxes": [_box("右文", 50, 300, 300, 360, 0)]})
    return [
        _region("left", 0, 0, 200, 200, 0.2),
        _region("right", 500, 250, 850, 400, 0.25),
    ]


def test_publish_and_published_query(client):
    iid = "pub-img"
    regions = _setup_publish_image(client, iid)

    acc = _accept(client, iid, regions)
    assert acc.status_code == 200
    body = acc.json()
    assert body["all_passed"] is True
    assert body["overall_verdict"] == "pass"
    assert body["counts"] == {"pass": 2, "pending_rescan": 0, "missing_scan": 0}
    fp = body["acceptance_fingerprint"]

    pub = _publish(client, iid, regions, fp)
    assert pub.status_code == 201, pub.text
    published = pub.json()
    assert published["image_id"] == iid
    assert published["overall_verdict"] == "pass"
    assert published["acceptance_state_version"] == body["state_version"]
    assert published["state_version"] == published["acceptance_state_version"] + 1
    assert published["pages"]["left"]["status"] == "initial_registered"
    assert published["pages"]["right"]["text"] == "初次右页"
    assert [x["verdict"] for x in published["regions"]] == ["pass", "pass"]

    got = client.get(f"/api/images/{iid}/published-pages")
    assert got.status_code == 200, got.text
    p = got.json()["publication"]
    assert p["publication_id"] == published["publication_id"]
    assert p["acceptance_state_version"] == body["state_version"]
    assert p["published_state_version"] == published["state_version"]
    assert p["acceptance_fingerprint"] == fp
    assert p["pages"]["left"]["boxes"][0]["text"] == "左文"
    assert p["pages"]["right"]["boxes"][0]["text"] == "右文"
    assert [x["verdict_cn"] for x in p["regions"]] == ["通过", "通过"]

    # 验收后、发布前 OCR 数据被替换：指纹过期 → 409，且不写入。
    client.post("/api/ocr-results", json={
        "crop_version": f"{iid}-init", "side": "right", "text": "右页改版",
        "boxes": [_box("右文改", 50, 600, 300, 700, 0)]})
    stale = _publish(client, iid, regions, fp)
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "ACCEPTANCE_STALE"

    # 重新验收：右页新框已不在验收区 → 漏扫，不能发布。
    fresh = _accept(client, iid, regions).json()
    assert fresh["overall_verdict"] == "missing_scan"
    not_passed = _publish(client, iid, regions, fresh["acceptance_fingerprint"])
    assert not_passed.status_code == 409
    assert not_passed.json()["error"]["code"] == "ACCEPTANCE_NOT_PASSED"

    # 上述两次失败均未写入：全文库仍按图查到上一次发布结果。
    still = client.get(f"/api/images/{iid}/published-pages").json()["publication"]
    assert still["publication_id"] == published["publication_id"]
    assert still["pages"]["right"]["text"] == "初次右页"
    assert still["published_state_version"] == published["state_version"]

    # 缺少验收指纹 → 422（不能跳过“数据仍现行”的确认）。
    r = _publish(client, iid, regions)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "PUBLISH_FINGERPRINT_REQUIRED"


def test_publish_rejects_failed_acceptance_without_writing(client):
    iid = "pub-fail"
    client.post("/api/images", json={
        "image_id": iid, "width": 1000, "height": 800, "seam_x": 500})
    regions = [_region("empty", 0, 0, 200, 200, 0.5)]
    acc = _accept(client, iid, regions).json()
    assert acc["overall_verdict"] == "missing_scan"
    r = _publish(client, iid, regions, acc["acceptance_fingerprint"])
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ACCEPTANCE_NOT_PASSED"
    assert client.get(f"/api/images/{iid}/published-pages").status_code == 404
    assert "PUBLICATION_NOT_FOUND" in client.get(
        f"/api/images/{iid}/published-pages").json()["error"]["code"]


def test_write_failure_keeps_last_published_result(client, monkeypatch):
    iid = "pub-write-fail"
    regions = _setup_publish_image(client, iid)
    acc = _accept(client, iid, regions).json()
    first = _publish(client, iid, regions, acc["acceptance_fingerprint"])
    assert first.status_code == 201
    old = first.json()

    # 让发布写事务在提交前的最后一次写失败：整体回滚，不留下半次发布。
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated write failure during publish")

    monkeypatch.setattr(client.app.state.db, "next_state_version", _boom)
    # TestClient 默认会把服务端异常抛回测试；这里断言写入确实失败。
    with pytest.raises(RuntimeError, match="simulated write failure during publish"):
        _publish(client, iid, regions, acc["acceptance_fingerprint"])

    got = client.get(f"/api/images/{iid}/published-pages")
    assert got.status_code == 200, got.text
    p = got.json()["publication"]
    assert p["publication_id"] == old["publication_id"]
    assert p["published_state_version"] == old["state_version"]
    assert p["acceptance_fingerprint"] == acc["acceptance_fingerprint"]
    # 状态版本未推进，证明写事务回滚。
    assert client.get("/api/images").json()["state_version"] == old["state_version"]
    # 也没有留下半条发布行。
    detail = client.get(f"/api/images/{iid}/published-pages").json()
    assert detail["publication"]["publication_id"] == old["publication_id"]

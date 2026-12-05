"""请求/响应数据模型（FastAPI + Pydantic v2）。

坐标约定（全系统统一）
----------------------
* 原图坐标：以原图左上角为原点，``x`` 向右、``y`` 向下，单位为像素；
  竖直页缝 ``seam_x`` 是原图中的竖直分割线 x 坐标。
* 页内坐标：相对于裁页版号切出的单页图像左上角；
  左页裁切区间为原图 ``x ∈ [0, seam_x]``，右页为 ``x ∈ [seam_x, width]``。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

Side = Literal["left", "right"]
CropKind = Literal["initial", "rescan", "unknown"]
Verdict = Literal["pass", "pending_rescan", "missing_scan"]


class BoxIn(BaseModel):
    """页内像素框（轴对齐矩形）。"""

    seq: int | None = Field(default=None, description="框序号；缺省按提交顺序编号")
    text: str | None = Field(default=None, description="该框识别出的文字")
    x1: int = Field(ge=0)
    y1: int = Field(ge=0)
    x2: int = Field(ge=0)
    y2: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_rect(self) -> "BoxIn":
        if self.x2 <= self.x1 or self.y2 <= self.y1:
            raise ValueError("像素框必须满足 x2 > x1 且 y2 > y1（左上/右下）")
        return self


class ImageCreate(BaseModel):
    """登记一张对开旧报原图的尺寸与初始竖直页缝。"""

    image_id: str = Field(min_length=1, max_length=128, description="原图唯一编号")
    width: int = Field(gt=0, le=200000, description="原图宽（像素）")
    height: int = Field(gt=0, le=200000, description="原图高（像素）")
    seam_x: int = Field(gt=0, description="初始竖直页缝 x（原图坐标，0 < seam_x < width）")
    title: str | None = Field(default=None, max_length=512)


class SeamChangeIn(BaseModel):
    """档案员改缝请求；每张图仅允许成功改缝一次。"""

    seam_x: int = Field(gt=0, description="新的现行竖直页缝 x（原图坐标）")
    reason: str | None = Field(default=None, max_length=1024)


class CropVersionCreate(BaseModel):
    """登记裁页版号及其切页几何（也可在 OCR 回传时内嵌补登）。"""

    crop_version: str = Field(min_length=1, max_length=128)
    image_id: str = Field(min_length=1, max_length=128)
    seam_x: int = Field(gt=0, description="该版裁页所用竖直缝位（原图坐标）")
    kind: CropKind = Field(default="unknown", description="initial=初次裁页；rescan=改缝后复扫裁页")
    label: str | None = Field(default=None, max_length=256)


class OcrResultIn(BaseModel):
    """按裁页版号 + 左右页接收的整页 OCR 回传。

    ``text`` 为整页文字；``boxes`` 为页内像素框。复扫回传即使
    ``text=""`` 且 ``boxes=[]`` 也是一次有效复扫（空结果也算）。
    """

    crop_version: str = Field(min_length=1, max_length=128)
    side: Side
    text: str = Field(default="", description="整页文字（可空；空串表示空结果）")
    boxes: list[BoxIn] = Field(default_factory=list)

    # 裁页版号未预先登记时，用以下字段随回传补登切页几何，
    # 否则无法把页内框还原到原图。
    image_id: str | None = Field(default=None, max_length=128)
    crop_seam_x: int | None = Field(default=None, gt=0)
    kind: CropKind = Field(default="unknown")
    label: str | None = Field(default=None, max_length=256)


class RegionIn(BaseModel):
    """原图上圈出的印刷区（验收区），坐标为原图像素坐标。"""

    region_id: str = Field(min_length=1, max_length=128, description="区编号（同一请求内唯一）")
    x1: int = Field(ge=0)
    y1: int = Field(ge=0)
    x2: int = Field(ge=0)
    y2: int = Field(ge=0)
    min_coverage: float = Field(
        gt=0, le=1, description="该区要求的最低覆盖率（0,1]；按区内被有字框覆盖的面积占比计"
    )

    @model_validator(mode="after")
    def _check_rect(self) -> "RegionIn":
        if self.x2 <= self.x1 or self.y2 <= self.y1:
            raise ValueError("验收区必须满足 x2 > x1 且 y2 > y1（左上/右下）")
        return self


class RegionAcceptanceIn(BaseModel):
    """按图验收请求：逐区给出编号、原图像素矩形与最低覆盖率。"""

    regions: list[RegionIn] = Field(min_length=1, description="验收区列表（区编号不可重复）")


class PublishIn(RegionAcceptanceIn):
    """发布请求：附带验收响应中的 ``acceptance_fingerprint``。

    发布时会在同一个写事务内重算验收，并核对校验指纹，确保
    “验收所用的 OCR 数据仍是现行结果”。
    """

    acceptance_fingerprint: str | None = Field(
        default=None,
        description="取自验收响应；用于确认验收后 OCR 数据未被替换（缺失则拒绝发布）",
    )

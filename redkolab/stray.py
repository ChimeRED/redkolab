# SPDX-License-Identifier: GPL-3.0-or-later
"""红红子lab 场景维护：扫描并清理游离体块（2.25.0）

一个**独立模块**：面板「场景维护」只放一个主按钮
「扫描并清理游离体块」；点一下 → 扫描 → 分析 → 结果预览弹窗 →
用户**明确确认**之后才执行安全清理。默认只扫描，不碰场景。

纯本地实现，不联网：本插件原本就没有任何 DeepSeek / API / 网络客户端
（全文只有一个 ``"api_key"`` 字符串，那是迁移包的凭据黑名单），
所以 API 不可用时这个功能照样完整工作。

## 为什么不用「坐标 > 1000 就算异常」

场景里的坐标绝对值没有意义：一个 301 MB 的班级场景里，正常资产铺满几千单位很常见。
判据全部换成**局部相对量**：

1. 以「所属集合 / 实例分支」为基准做局部空间聚类；
2. 包围盒中心 + 尺寸，用**距离中位数**与 **MAD**（中位数绝对偏差）找异常值，
   阈值 = ``max(中位数 + 3.5 x MAD, 中位数 x 4, 局部对象尺寸中位数 x 3)``；
3. 集合实例**逐实例展开**（``acc = 实例空物体的 matrix_world``，
   嵌套时 ``acc = 父实例 acc x 子空物体 matrix_world``），
   成员位置 = ``acc`` 作用在该物体 ``matrix_world`` 包围盒中心上，
   **不同实例绝不合并判断**；内部集合引用循环有 visited 集合 + 深度上限。

## 布尔引用安全（最重要）

删除前遍历**所有**物体的 Boolean Modifier，同时查
``operand_type == 'OBJECT'`` 的 ``mod.object`` 与 ``'COLLECTION'`` 的
``mod.collection.objects``，一次遍历建成 ``{被引用体: [宿主, ...]}``（O(N+M)）。

判定分五档（见 :func:`classify_status`）：

* **A 可清理**：隐藏 + 明显偏离所属主体 + 无布尔引用 + 无子级 + 无其它依赖；
* **B 布尔引用保护**：被一个或多个布尔修改器引用 → 禁止自动删除；
* **C 需人工检查**：有父子关系 / 集合实例依赖 / 共享依赖 / 归属不确定；
* **D 只报告**：原本就指向空对象的布尔修改器（切割体早已缺失）；
* **E 保留**：巨型线框板与正常组外资产，不能因为尺寸大或坐标远就删。

**任何情况下都不会通过删刀具间接破坏正常模型的布尔效果。**

## 安全清理

1. 当前文件未保存 → 提示先保存并中止；
2. 执行前另存一份独立备份 ``<目录>/<名字>_stray_backup_<时间戳>.blend``
   （``save_as_mainfile(copy=True)``，不覆盖原始文件、不切换当前文件）；
3. 备份成功（``os.path.isfile`` + 大小 > 0 + 备份路径 != 源路径）后才允许删除；
4. 删除前**重新扫描一遍**，只删掉的既是本次预览里的候选、又在复查里仍是 A 档的对象；
5. 只用 ``bpy.data.objects.remove(..., do_unlink=True)``（理由见
   :class:`HHZ_OT_cleanup_stray_blocks` 的注释），算符带 ``'UNDO'``，可 Ctrl+Z；
6. 不改其它物体的 Loc/Rot/Scale、Mesh、材质、骨骼、布尔修改器、
   Collection Instance 引用与偏移，不 Purge Orphan Data，不 Make Local。

## 结构

纯函数层（函数体内**没有 bpy**，只吃普通数据结构，见 :data:`PURE_API`）：
聚类、异常值、引用表、判定、报告文本全部在这里，无头也能测。
bpy 适配层（``collect_scene`` / ``scan`` / ``cleanup`` / ``write_report`` /
``locate_object``）只负责把 bpy 数据摊平成普通 dict、再把结论落回场景。
"""

import datetime
import math
import os
import time

import bpy
from bpy.props import BoolProperty, StringProperty

from . import compat, pages

# --------------------------------------------------------------------- 常量

#: 参与几何判定的物体类型（空物体只当实例锚点，不算几何体）
GEOMETRY_TYPES = ('MESH', 'CURVE', 'SURFACE', 'META', 'FONT')

#: 名字特征（沿用 2.22.0 刀具判据的关键词表，小写比较）
STRAY_NAME_KEYWORDS = ("zml_cutter", "cutter", "boolean", "bool", "切割")

#: 判定档位
STATUS_NORMAL = "N"
STATUS_CANDIDATE = "A"
STATUS_BOOLEAN = "B"
STATUS_MANUAL = "C"
STATUS_EMPTY_BOOLEAN = "D"
STATUS_RETAIN = "E"
STATUS_UNKNOWN = "U"

STATUS_LABELS = {
    STATUS_NORMAL: "正常",
    STATUS_CANDIDATE: "可清理",
    STATUS_BOOLEAN: "布尔引用保护",
    STATUS_MANUAL: "需人工检查",
    STATUS_EMPTY_BOOLEAN: "空布尔修改器（只报告）",
    STATUS_RETAIN: "保留（巨型 / 组外资产）",
    STATUS_UNKNOWN: "无法确定归属",
}

STATUS_SUGGESTIONS = {
    STATUS_NORMAL: "无需处理",
    STATUS_CANDIDATE: "可在预览里勾掉后执行安全清理（会先备份）",
    STATUS_BOOLEAN: "不删；要清理得先在布尔修改器里换成别的切割体",
    STATUS_MANUAL: "先人工确认归属，再决定移动或删除",
    STATUS_EMPTY_BOOLEAN: "只报告；修布尔修改器本身，不动任何物体",
    STATUS_RETAIN: "保留；尺寸大或位置远都不作为删除依据",
    STATUS_UNKNOWN: "不删；先把它归到一个明确的集合里再复查",
}

#: 保护优先级：同一个物体在多处出现时取**最保护**的那一档
PROTECTION_ORDER = (
    STATUS_BOOLEAN, STATUS_MANUAL, STATUS_RETAIN, STATUS_UNKNOWN,
    STATUS_CANDIDATE, STATUS_NORMAL,
)

#: 局部聚类最少成员数：少于这个数就不做统计（否则中位数没有意义）
CLUSTER_MIN_MEMBERS = 4

#: 异常值判据（MAD / 中位数倍数）
MAD_K = 3.5
MEDIAN_FACTOR = 4.0
SIZE_FACTOR = 3.0

#: 巨型判据：局部中位尺寸的多少倍算「巨型」（只看尺寸，不看坐标）
GIANT_RATIO = 8.0

#: 整支偏离实例锚点的判据：到锚点的距离中位数 > 这个倍数 x 局部尺度
ANCHOR_RATIO = 20.0

#: 实例嵌套深度上限（防病态场景把递归打穿）
INSTANCE_DEPTH_LIMIT = 8

#: 根集合（Scene Collection）不算局部基准：用它等于用「场景整体中心」，被明令禁止
ROOT_CLUSTER_KEY = "__root__"

#: 预览弹窗最多画多少行（报告文件里是全量）
PREVIEW_ROW_LIMIT = 40

#: 报告文件名前缀
REPORT_PREFIX = "blender_stray_cleanup_report_"

#: 备份文件名后缀
BACKUP_SUFFIX = "_stray_backup_"

#: 纯函数清单：函数体内不允许出现 bpy（真机测试用 AST 断言，见 tools/blender_test.py）
PURE_API = (
    "median", "median_absolute_deviation", "robust_threshold", "distance",
    "median_center", "matrix_identity", "matrix_multiply", "point_apply",
    "format_vector", "format_number", "collection_depths", "subtree_objects",
    "build_reference_table", "instance_branches", "local_cluster_keys",
    "cluster_spatial_stats", "outlier_names", "branch_is_displaced",
    "classify_status", "is_anomaly", "analyze", "preview_counters",
    "candidate_names", "report_stamp", "report_file_name", "preview_rows",
    "report_lines", "cleanup_lines", "verdict_rank", "empty_boolean_rows",
    "key_is_root", "_shared_reasons", "_instance_notes", "_local_members",
    "_walk_instance", "_anomaly_block",
)

# ------------------------------------------------------------- 纯函数层开始


def median(values):
    """中位数（纯函数；空列表返回 0.0）。"""
    data = sorted(float(v) for v in values or ())
    if not data:
        return 0.0
    middle = len(data) // 2
    if len(data) % 2:
        return data[middle]
    return (data[middle - 1] + data[middle]) / 2.0


def median_absolute_deviation(values, center=None):
    """中位数绝对偏差 MAD（纯函数）。"""
    data = [float(v) for v in values or ()]
    if not data:
        return 0.0
    if center is None:
        center = median(data)
    return median([abs(value - center) for value in data])


def robust_threshold(values, k=MAD_K, factor=MEDIAN_FACTOR, floor=0.0):
    """把一组距离压成异常阈值（纯函数）。

    阈值 = ``max(中位数 + k x 1.4826 x MAD, 中位数 x factor, floor)``。
    三样本里任一条件成立才算异常，既不会被一串小抖动带跑，
    也不会因为「整组都挤在原点」而把正常物体当成异常。
    """
    data = [float(v) for v in values or ()]
    center = median(data)
    mad = median_absolute_deviation(data, center)
    sigma = 1.4826 * mad
    return {
        "median": center,
        "mad": mad,
        "sigma": sigma,
        "floor": float(floor or 0.0),
        "threshold": max(center + k * sigma, center * factor, float(floor or 0.0)),
    }


def distance(left, right):
    """两个三元点的欧氏距离（纯函数）。"""
    dx = float(left[0]) - float(right[0])
    dy = float(left[1]) - float(right[1])
    dz = float(left[2]) - float(right[2])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def median_center(points):
    """逐分量中位数得到的中心点（纯函数；对少量离群点不敏感）。"""
    data = list(points or ())
    if not data:
        return (0.0, 0.0, 0.0)
    return (
        median([point[0] for point in data]),
        median([point[1] for point in data]),
        median([point[2] for point in data]),
    )


def matrix_identity():
    """单位矩阵（行主序 16 元元组，纯函数）。"""
    return (1.0, 0.0, 0.0, 0.0,
            0.0, 1.0, 0.0, 0.0,
            0.0, 0.0, 1.0, 0.0,
            0.0, 0.0, 0.0, 1.0)


def matrix_multiply(left, right):
    """两个行主序 4x4 矩阵相乘（纯函数，用于逐实例展开嵌套实例变换）。"""
    a = tuple(float(v) for v in left)
    b = tuple(float(v) for v in right)
    result = [0.0] * 16
    for row in range(4):
        for column in range(4):
            total = 0.0
            for inner in range(4):
                total += a[row * 4 + inner] * b[inner * 4 + column]
            result[row * 4 + column] = total
    return tuple(result)


def point_apply(matrix, point):
    """把 4x4 矩阵作用在点上（纯函数；只算平移 + 线性部分，不做透视除法）。"""
    m = tuple(float(v) for v in matrix)
    x = float(point[0])
    y = float(point[1])
    z = float(point[2])
    return (
        m[0] * x + m[1] * y + m[2] * z + m[3],
        m[4] * x + m[5] * y + m[6] * z + m[7],
        m[8] * x + m[9] * y + m[10] * z + m[11],
    )


def format_vector(point):
    """三元点 -> 人读文本（纯函数）。"""
    return "({:.2f}, {:.2f}, {:.2f})".format(
        float(point[0]), float(point[1]), float(point[2]))


def format_number(value):
    """数字 -> 人读文本（纯函数；尺寸很长时用科学计数没意义，统一 3 位小数）。"""
    try:
        return "{:.3f}".format(float(value))
    except Exception:
        return "?"


def collection_depths(collections):
    """每个集合在树里的深度（纯函数；父子链有环时靠 guard 停住）。"""
    depths = {}
    for name in collections or ():
        depth = 0
        current = (collections.get(name) or {}).get("parent")
        guard = 0
        while current and current in collections and guard < 64:
            depth += 1
            current = (collections.get(current) or {}).get("parent")
            guard += 1
        depths[name] = depth
    return depths


def subtree_objects(collections, root, cache=None):
    """集合子树里的全部物体名（纯函数；visited 集合防循环引用）。"""
    if cache is not None and root in cache:
        return cache[root]
    found = []
    seen_names = set()
    seen_collections = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current in seen_collections:
            continue
        seen_collections.add(current)
        info = collections.get(current) or {}
        for name in info.get("objects") or ():
            if name in seen_names:
                continue
            seen_names.add(name)
            found.append(name)
        for child in info.get("children") or ():
            if child not in seen_collections:
                stack.append(child)
    if cache is not None:
        cache[root] = found
    return found


def build_reference_table(modifier_rows):
    """一次遍历建好布尔引用表（纯函数，O(N+M)）。

    ``modifier_rows`` 每项：``{"host", "modifier", "operation", "operand_type",
    "object", "collection_objects"}``。返回：

    * ``references``：``{被引用体: [{"host", "modifier", "operation"}, ...]}``
      —— 同时覆盖 ``operand_type == 'OBJECT'`` 的 ``mod.object`` 与
      ``'COLLECTION'`` 的 ``mod.collection.objects``；
    * ``empty_targets``：指向空对象的布尔修改器（D 档，只报告）；
    * ``modifier_count`` / ``referenced_count``：统计。
    """
    references = {}
    empty_targets = []
    modifier_count = 0
    for row in modifier_rows or ():
        if not row:
            continue
        modifier_count += 1
        host = row.get("host") or "?"
        modifier = row.get("modifier") or "?"
        operation = row.get("operation") or "?"
        operand_type = row.get("operand_type") or "OBJECT"
        if operand_type == "COLLECTION":
            targets = [name for name in (row.get("collection_objects") or ()) if name]
            if not targets:
                empty_targets.append({
                    "host": host, "modifier": modifier, "operation": operation,
                    "kind": "集合布尔但集合为空",
                })
        else:
            target = row.get("object")
            targets = [target] if target else []
            if not target:
                empty_targets.append({
                    "host": host, "modifier": modifier, "operation": operation,
                    "kind": "物体布尔但修改器指向空对象",
                })
        for name in targets:
            references.setdefault(name, []).append({
                "host": host, "modifier": modifier, "operation": operation,
            })
    return {
        "references": references,
        "empty_targets": empty_targets,
        "modifier_count": modifier_count,
        "referenced_count": len(references),
    }


def _walk_instance(accumulated, collection_name, records, collections, instances,
                   members, seen_names, seen_instances, depth, cache):
    """逐实例展开一个分支（内部函数，纯函数）。"""
    if depth > INSTANCE_DEPTH_LIMIT:
        return
    for name in subtree_objects(collections, collection_name, cache):
        if name in seen_names:
            continue
        record = records.get(name)
        if record is None:
            continue
        seen_names.add(name)
        nested = instances.get(name)
        point = point_apply(accumulated, record["center"])
        if nested:
            if name in seen_instances:
                # 循环实例：记住并跳过这一层，绝不无限递归
                continue
            seen_instances.add(name)
            _walk_instance(
                matrix_multiply(accumulated, record["matrix"]), nested,
                records, collections, instances, members, seen_names,
                seen_instances, depth + 1, cache)
            continue
        members.append({
            "name": name,
            "center": point,
            "size": max(float(v) for v in record["size"]) if record["size"] else 0.0,
            "mesh": record["type"] in GEOMETRY_TYPES,
        })
    return members


def instance_branches(records, collections, instances, cache=None):
    """把每个集合实例展开成一个独立分支（纯函数）。

    位置一律用 ``obj.matrix_world``（记录里的 ``matrix``）逐实例算：
    根实例 ``acc = 空物体 matrix_world``，嵌套实例
    ``acc = 父 acc x 子空物体 matrix_world``，成员位置 = ``acc`` 作用在
    该物体 ``matrix_world`` 下的包围盒中心上。**不同实例永远分开统计。**
    """
    branches = []
    for empty_name in sorted(instances or ()):
        collection_name = instances[empty_name]
        record = records.get(empty_name)
        if record is None or not collection_name:
            continue
        members = _walk_instance(
            record["matrix"], collection_name, records, collections, instances,
            [], set(), set([empty_name]), 0, cache)
        branches.append({
            "id": empty_name,
            "collection": collection_name,
            "anchor": record["center"],
            "matrix": record["matrix"],
            "members": members,
        })
    return branches


def _local_members(collections, collection_name, records, instanced, cache=None):
    """某个集合子树里、**没有**被实例化的几何物体名（纯函数）。"""
    result = []
    for name in subtree_objects(collections, collection_name, cache):
        record = records.get(name)
        if record is None:
            continue
        if record["type"] not in GEOMETRY_TYPES:
            continue
        if any(item in instanced for item in record["collections"]):
            continue
        result.append(name)
    return result


def local_cluster_keys(records, collections, instanced, cache=None):
    """给每个非实例物体定一个「局部基准集合」（纯函数）。

    规则（逐级上溯）：

    1. 物体所属集合里**最深**的那个；
    2. 该集合子树的几何成员 < :data:`CLUSTER_MIN_MEMBERS` 就往父集合走；
    3. 走到根集合（Scene Collection，``parent`` 为空）仍然不够 →
       :data:`ROOT_CLUSTER_KEY`，也就是「无法确定归属」——
       用根集合当基准等于用场景整体中心，被需求明令禁止。

    已经在实例分支里的物体不参与这套聚类（它们在分支里逐实例判断）。
    """
    depths = collection_depths(collections)
    keys = {}
    for name in sorted(records or ()):
        record = records[name]
        if record["type"] not in GEOMETRY_TYPES:
            continue
        owners = [item for item in record["collections"] if item in collections]
        if any(item in instanced for item in owners):
            continue
        if not owners:
            keys[name] = ROOT_CLUSTER_KEY
            continue
        owners.sort(key=lambda item: (-depths.get(item, 0), item))
        current = owners[0]
        guard = 0
        while current and guard < 64:
            if len(_local_members(collections, current, records, instanced, cache)) \
                    >= CLUSTER_MIN_MEMBERS:
                break
            current = (collections.get(current) or {}).get("parent")
            guard += 1
        if current and (collections.get(current) or {}).get("parent") is None:
            current = None
        keys[name] = current or ROOT_CLUSTER_KEY
    return keys


def cluster_spatial_stats(members):
    """一个局部簇的空间统计（纯函数；成员太少返回 ``None``）。

    输入 ``[{"name", "center", "size"}]``；输出中心、各成员到中心的距离、
    MAD 阈值与局部尺寸中位数。
    """
    mesh_members = [item for item in members or () if item.get("mesh", True)]
    if len(mesh_members) < CLUSTER_MIN_MEMBERS:
        return None
    centers = [item["center"] for item in mesh_members]
    sizes = [float(item.get("size") or 0.0) for item in mesh_members]
    center = median_center(centers)
    distances = [distance(point, center) for point in centers]
    size_median = median(sizes)
    stats = robust_threshold(distances, floor=size_median * SIZE_FACTOR)
    return {
        "center": center,
        "members": mesh_members,
        "distances": distances,
        "size_median": size_median,
        "stats": stats,
    }


def outlier_names(spatial):
    """簇内异常成员 ``{名字: 距离}``（纯函数）。"""
    if not spatial:
        return {}
    limit = spatial["stats"]["threshold"]
    return {
        item["name"]: span
        for item, span in zip(spatial["members"], spatial["distances"])
        if span > limit
    }


def branch_is_displaced(spatial, anchor, ratio=ANCHOR_RATIO):
    """整支是否明显偏离实例锚点（纯函数）。

    只用来报「整组一起飞了」（C 档，需人工检查），**永不作为删除依据**。
    判据是相对量：到锚点的距离中位数 > ``ratio`` x 局部尺度（实体尺寸中位数
    与簇半径里较大的那个），不是「坐标 > 某个绝对值」。
    """
    if not spatial:
        return False, 0.0, 0.0
    spans = [distance(item["center"], anchor) for item in spatial["members"]]
    span_median = median(spans)
    scale = max(spatial["size_median"], spatial["stats"]["median"], 1e-6)
    limit = float(ratio) * scale
    return span_median > limit, span_median, limit


def verdict_rank(status):
    """档位的保护强度（数字越小越保护，纯函数）。"""
    try:
        return PROTECTION_ORDER.index(status)
    except ValueError:
        return len(PROTECTION_ORDER)


def is_anomaly(record, factors):
    """这个物体算不算「异常体块」（纯函数）。

    硬证据（任一即可）：位置偏离局部主体、整支偏离实例锚点、尺寸被缩没。
    弱证据要凑够 2 条：隐藏 / 线框显示 / 名字像刀具 / 巨型线框板。
    单条「线框显示」不算异常 —— 场景里 515 个 WIRE 里绝大多数是正常刀具。
    """
    strong = bool(factors.get("outlier") or factors.get("branch_displaced")
                  or factors.get("degenerate"))
    medium = (int(bool(record.get("hidden"))) + int(bool(record.get("wire")))
              + int(bool(record.get("name_match"))) + int(bool(factors.get("giant_wire"))))
    return bool(strong or medium >= 2)


def classify_status(record, factors):
    """按 A/B/C/D/E/U 判定档位（纯函数），返回 ``(档位, 原因列表)``。"""
    reasons = []
    reference_count = int(factors.get("references") or 0)
    if reference_count:
        reasons.append("被 {} 个布尔修改器引用".format(reference_count))
        for host in (factors.get("hosts") or ())[:4]:
            reasons.append("宿主 {}".format(host))
        return STATUS_BOOLEAN, reasons

    children = record.get("children") or []
    if children:
        reasons.append("下面挂着 {} 个子物体".format(len(children)))
        return STATUS_MANUAL, reasons
    if record.get("parent"):
        reasons.append("有父级 {}".format(record["parent"]))
        return STATUS_MANUAL, reasons
    if factors.get("shared"):
        for text in (factors.get("shared_reasons") or ())[:3]:
            reasons.append(text)
        return STATUS_MANUAL, reasons
    if factors.get("giant"):
        reasons.append("尺寸是局部中位数的 {:.1f} 倍，按规则 E 保留".format(
            float(factors.get("giant_ratio") or 0.0)))
        return STATUS_RETAIN, reasons
    if not factors.get("outlier"):
        # 不是「相对自己人偏离」就不进 A 档：整组一起飞只报人工检查
        if factors.get("branch_displaced"):
            reasons.append("整组一起偏离实例锚点：先确认是移回原位还是删除，本工具不自动删")
            return STATUS_MANUAL, reasons
        if not factors.get("cluster_known"):
            reasons.append("局部基准不成立（归属集合成员太少或只有根集合）")
            return STATUS_UNKNOWN, reasons
        reasons.append("隐藏但位置在局部主体范围内")
        return STATUS_MANUAL, reasons
    if not record.get("hidden"):
        reasons.append("可见对象，位置偏离只作提示")
        return STATUS_MANUAL, reasons
    reasons.append("隐藏 + 偏离局部主体")
    reasons.append("无布尔引用、无子级、无共享依赖")
    return STATUS_CANDIDATE, reasons


def _shared_reasons(record, instanced):
    """共享依赖的具体原因（纯函数）。

    这里只放**真的会让删除牵连别人**的依赖：同一个网格数据被多个物体共用、
    物体同时挂在多个集合里。**「所在集合被实例引用」不算阻断** ——
    在这种班级场景里几乎每个体块都在某个被实例化的组里，把它当阻断项
    等于让 A 档永远为空（真机实测：3481 对象 / 939 个实例，A 档会是 0 个）。
    从被实例引用的集合里删掉一个游离体块，本来就是要同时修好所有实例。
    这一条只作为报告里的**提示**写进 :func:`_instance_notes`。
    """
    reasons = []
    collections = record.get("collections") or []
    if len(collections) > 1:
        reasons.append("同时属于 {} 个集合（跨集合共享）".format(len(collections)))
    if int(record.get("data_users") or 0) > 1:
        reasons.append("网格数据被 {} 个物体共用".format(record["data_users"]))
    return reasons


def _instance_notes(record, instanced):
    """「所在集合被实例引用」的提示（纯函数，只写进原因，不阻断）。"""
    notes = []
    for name in record.get("collections") or ():
        if name in instanced:
            notes.append("所在集合 {} 被实例引用，删除会同时影响这些实例".format(name))
            break
    count = len(record.get("instances") or ())
    if count:
        notes.append("位于 {} 个集合实例分支内".format(count))
    return notes


def analyze(records, collections, instances, modifier_rows, elapsed=0.0, meta=None,
            collection_count=None):
    """整条扫描管线（纯函数）：聚类 → 异常 → 引用 → 判定 → 报告数据。

    ``records``：``{物体名: 记录 dict}``，记录字段见 :func:`collect_scene`。
    ``collection_count``：用户口径的集合数（``len(bpy.data.collections)``，
    不含场景根集合）；不传就按 ``len(collections)`` 算。
    返回一个可以直接交给 UI / 报告渲染的 dict。
    """
    records = records or {}
    collections = collections or {}
    instances = instances or {}
    cache = {}
    table = build_reference_table(modifier_rows)
    references = table["references"]
    instanced = set(instances.values())

    sizes = [max(float(v) for v in record["size"]) if record["size"] else 0.0
             for record in records.values() if record["type"] in GEOMETRY_TYPES]
    scene_size_median = median(sizes)
    giant_limit = scene_size_median * GIANT_RATIO

    # ---- 1) 逐实例分支 ----
    branches = instance_branches(records, collections, instances, cache)
    branch_stats = {}
    for branch in branches:
        spatial = cluster_spatial_stats(branch["members"])
        displaced, span_median, span_limit = branch_is_displaced(
            spatial, branch["anchor"])
        branch_stats[branch["id"]] = {
            "spatial": spatial,
            "displaced": displaced,
            "anchor": branch["anchor"],
            "span_median": span_median,
            "span_limit": span_limit,
            "collection": branch["collection"],
            "member_count": len(branch["members"]),
        }

    # ---- 2) 普通局部簇 ----
    keys = local_cluster_keys(records, collections, instanced, cache)
    grouped = {}
    for name, key in keys.items():
        grouped.setdefault(key, []).append(name)
    cluster_stats = {}
    for key, names in grouped.items():
        members = [{"name": name, "center": records[name]["center"],
                    "size": max(float(v) for v in records[name]["size"]),
                    "mesh": True} for name in names]
        cluster_stats[key] = cluster_spatial_stats(members)

    # ---- 3) 逐物体判定 ----
    outlier_by_object = {}
    for key, spatial in cluster_stats.items():
        if not spatial:
            continue
        limit = spatial["stats"]["threshold"]
        for name, span in outlier_names(spatial).items():
            outlier_by_object[name] = ("集合 {}".format(key) if key != ROOT_CLUSTER_KEY
                                       else "场景根集合", span, limit)
    for branch in branches:
        info = branch_stats[branch["id"]]
        if not info["spatial"]:
            continue
        limit = info["spatial"]["stats"]["threshold"]
        for name, span in outlier_names(info["spatial"]).items():
            previous = outlier_by_object.get(name)
            if previous is None or span < previous[1]:
                outlier_by_object[name] = ("实例 {}".format(branch["id"]), span, limit)

    verdicts = {}
    anomalies = []
    for name in sorted(records):
        record = records[name]
        if record["type"] not in GEOMETRY_TYPES:
            continue
        owners = record.get("collections") or []
        shared_reasons = _shared_reasons(record, instanced)
        spatial_owner = outlier_by_object.get(name)
        outlier = spatial_owner is not None
        in_branch = any(item in instanced for item in owners)
        displaced = False
        branch_note = ""
        if in_branch:
            for branch_id in record.get("instances") or ():
                info = branch_stats.get(branch_id)
                if info and info["displaced"]:
                    displaced = True
                    branch_note = "实例 {} 整支偏离锚点 {:.1f}（阈值 {:.1f}）".format(
                        branch_id, info["span_median"], info["span_limit"])
                    break
        size_max = max(float(v) for v in record["size"]) if record["size"] else 0.0
        giant = bool(giant_limit > 0 and size_max > giant_limit)
        degenerate = bool(size_max <= max(1e-6, scene_size_median * 0.001))
        branch_known = any((branch_stats.get(item) or {}).get("spatial")
                           for item in (record.get("instances") or ()))
        factors = {
            "outlier": outlier,
            "branch_displaced": displaced,
            "degenerate": degenerate,
            "references": len(references.get(name) or ()),
            "hosts": sorted(set(item["host"] for item in references.get(name) or ())),
            "shared": bool(shared_reasons),
            "shared_reasons": shared_reasons,
            "giant": giant,
            "giant_ratio": (size_max / scene_size_median) if scene_size_median else 0.0,
            "giant_wire": bool(giant and record.get("wire")),
            "cluster_known": bool(outlier or branch_known
                                  or not key_is_root(keys.get(name))),
        }
        if factors["references"]:
            status, reasons = classify_status(record, factors)
            if status == STATUS_BOOLEAN and not is_anomaly(record, factors):
                # 正常干活的刀具：不算异常，只在统计里计入「被布尔引用」
                verdicts[name] = {"status": STATUS_BOOLEAN, "reasons": reasons,
                                  "listed": False, "factors": factors}
                continue
        if not is_anomaly(record, factors):
            verdicts[name] = {"status": STATUS_NORMAL, "reasons": [], "listed": False,
                              "factors": factors}
            continue
        status, reasons = classify_status(record, factors)
        if outlier and spatial_owner:
            reasons.insert(0, "距离局部基准「{}」中心 {:.1f}（阈值 {:.1f}）".format(
                spatial_owner[0], spatial_owner[1], spatial_owner[2]))
        if displaced and branch_note:
            reasons.insert(0, branch_note)
        for note in _instance_notes(record, instanced):
            reasons.append(note)
        if degenerate:
            reasons.append("包围盒尺寸接近 0（{:.4f}）".format(size_max))
        verdicts[name] = {"status": status, "reasons": reasons, "listed": True,
                          "factors": factors}
        anomalies.append({
            "name": name,
            "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "suggestion": STATUS_SUGGESTIONS.get(status, ""),
            "collections": list(owners),
            "loc": record["center"],
            "size": record["size"],
            "hidden": bool(record.get("hidden")),
            "wire": bool(record.get("wire")),
            "display": record.get("display") or "",
            "reference_count": factors["references"],
            "hosts": factors["hosts"],
            "reasons": [text for text in reasons if text],
            "cluster": spatial_owner[0] if spatial_owner else (
                "实例" if in_branch else keys.get(name, ROOT_CLUSTER_KEY)),
            "size_max": size_max,
        })

    order = {STATUS_CANDIDATE: 0, STATUS_BOOLEAN: 1, STATUS_MANUAL: 2,
             STATUS_RETAIN: 3, STATUS_UNKNOWN: 4}
    anomalies.sort(key=lambda item: (order.get(item["status"], 9),
                                     -float(item["size_max"]), item["name"]))

    candidates = [item["name"] for item in anomalies if item["status"] == STATUS_CANDIDATE]
    counters = {
        "total": len(records),
        "geometry": len([1 for record in records.values()
                         if record["type"] in GEOMETRY_TYPES]),
        "meshes": len([1 for record in records.values() if record["type"] == 'MESH']),
        "collections": (len(collections) if collection_count is None
                        else int(collection_count)),
        "instances": len(instances),
        "boolean_modifiers": table["modifier_count"],
        "referenced_cutters": table["referenced_count"],
        "hidden": len([1 for record in records.values() if record.get("hidden")]),
        "wire": len([1 for record in records.values() if record.get("wire")]),
        "empty_boolean": len(table["empty_targets"]),
        "anomalies": len(anomalies),
        "candidates": len(candidates),
        "protected": len([1 for item in anomalies if item["status"] == STATUS_BOOLEAN]),
        "manual": len([1 for item in anomalies if item["status"] == STATUS_MANUAL]),
        "retained": len([1 for item in anomalies if item["status"] == STATUS_RETAIN]),
        "unknown": len([1 for item in anomalies if item["status"] == STATUS_UNKNOWN]),
        "clusters": len([1 for key in cluster_stats if key != ROOT_CLUSTER_KEY]),
        "branches": len(branches),
    }
    return {
        "counters": counters,
        "anomalies": anomalies,
        "candidates": candidates,
        "verdicts": verdicts,
        "references": references,
        "empty_targets": table["empty_targets"],
        "clusters": {key: {"members": len(items)} for key, items in grouped.items()},
        "branches": [{"id": branch["id"], "collection": branch["collection"],
                      "anchor": branch["anchor"],
                      "member_count": branch_stats[branch["id"]]["member_count"],
                      "displaced": branch_stats[branch["id"]]["displaced"],
                      "span_median": branch_stats[branch["id"]]["span_median"],
                      "span_limit": branch_stats[branch["id"]]["span_limit"]}
                     for branch in branches],
        "scene_size_median": scene_size_median,
        "giant_limit": giant_limit,
        "elapsed": float(elapsed or 0.0),
        "meta": dict(meta or {}),
        "deleted": [],
        "backup": "",
    }


def key_is_root(key):
    """局部基准是否是「根集合」（纯函数）。"""
    return (not key) or key == ROOT_CLUSTER_KEY


def preview_counters(result):
    """预览弹窗顶部要显示的六个数字（纯函数）。"""
    counters = (result or {}).get("counters") or {}
    return {
        "total": counters.get("total", 0),
        "anomalies": counters.get("anomalies", 0),
        "candidates": counters.get("candidates", 0),
        "protected": counters.get("protected", 0),
        "manual": counters.get("manual", 0),
        "unknown": counters.get("unknown", 0),
        "retained": counters.get("retained", 0),
        "empty_boolean": counters.get("empty_boolean", 0),
    }


def candidate_names(result):
    """当前**允许自动删除**的对象名（纯函数；只有 A 档）。"""
    return list((result or {}).get("candidates") or ())


def preview_rows(result, limit=PREVIEW_ROW_LIMIT):
    """预览弹窗每一行的数据（纯函数）。"""
    rows = []
    for item in ((result or {}).get("anomalies") or ())[:limit]:
        rows.append({
            "name": item["name"],
            "status": item["status"],
            "status_label": item["status_label"],
            "collections": ", ".join(item["collections"]) or "(无集合)",
            "loc": format_vector(item["loc"]),
            "size": format_vector(item["size"]),
            "hidden": "是" if item["hidden"] else "否",
            "wire": "是" if item["wire"] else "否",
            "reference_count": item["reference_count"],
            "hosts": ", ".join(item["hosts"]) or "-",
            "reasons": "；".join(item["reasons"]) or "-",
            "suggestion": item["suggestion"],
            "deletable": item["status"] == STATUS_CANDIDATE,
        })
    return rows


def report_stamp(moment=None):
    """报告文件名里的时间戳 ``YYYYmmdd-HHMMSS``（纯函数）。"""
    moment = moment or datetime.datetime.now()
    return moment.strftime("%Y%m%d-%H%M%S")


def report_file_name(stamp=None):
    """报告文件名（纯函数）。"""
    return "{}{}.txt".format(REPORT_PREFIX, stamp or report_stamp())


def empty_boolean_rows(result):
    """D 档清单（纯函数）：指向空对象的布尔修改器。"""
    return list((result or {}).get("empty_targets") or ())


def _anomaly_block(item, index):
    """单个异常对象的报告块（纯函数）。"""
    lines = [
        "  [{}] {}".format(index, item["name"]),
        "      档位      : {} - {}".format(item["status"], item["status_label"]),
        "      所属集合  : {}".format(", ".join(item["collections"]) or "(无集合)"),
        "      世界坐标  : {}".format(format_vector(item["loc"])),
        "      包围盒尺寸: {}".format(format_vector(item["size"])),
        "      隐藏      : {}   线框显示: {}   显示类型: {}".format(
            "是" if item["hidden"] else "否",
            "是" if item["wire"] else "否",
            item["display"] or "-"),
        "      布尔引用  : {} 个    宿主: {}".format(
            item["reference_count"], ", ".join(item["hosts"]) or "-"),
        "      判定局部基准: {}".format(item["cluster"] or ROOT_CLUSTER_KEY),
        "      判定原因  : {}".format("；".join(item["reasons"]) or "-"),
        "      建议处理  : {}".format(item["suggestion"]),
    ]
    return lines


def report_lines(result, title="扫描报告", extra=None):
    """整份报告正文（纯函数，返回行列表）。"""
    result = result or {}
    counters = (result or {}).get("counters") or {}
    meta = (result or {}).get("meta") or {}
    lines = []
    lines.append("=" * 78)
    lines.append("红红子lab 场景维护 - {}".format(title))
    lines.append("=" * 78)
    lines.append("")

    lines.append("--- 一、场景基本信息 ---")
    lines.append("  生成时间      : {}".format(meta.get("time") or ""))
    lines.append("  Blender 版本  : {}".format(meta.get("blender") or ""))
    lines.append("  插件版本      : {}".format(meta.get("addon") or ""))
    lines.append("  当前 .blend   : {}".format(meta.get("filepath") or "(未保存)"))
    lines.append("  对象总数      : {}".format(counters.get("total", 0)))
    lines.append("  网格对象      : {}".format(counters.get("meshes", 0)))
    lines.append("  集合数        : {}".format(counters.get("collections", 0)))
    lines.append("  集合实例空物体: {}".format(counters.get("instances", 0)))
    lines.append("  布尔修改器    : {}".format(counters.get("boolean_modifiers", 0)))
    lines.append("  被引用的切割体: {}".format(counters.get("referenced_cutters", 0)))
    lines.append("  视口隐藏对象  : {}".format(counters.get("hidden", 0)))
    lines.append("  WIRE 显示对象 : {}".format(counters.get("wire", 0)))
    lines.append("  空布尔修改器  : {}".format(counters.get("empty_boolean", 0)))
    lines.append("  库链接对象    : {}".format(meta.get("linked") or 0))
    lines.append("")

    lines.append("--- 二、扫描统计 ---")
    lines.append("  扫描耗时      : {:.3f} 秒".format(float(result.get("elapsed") or 0.0)))
    lines.append("  参与判定的几何物体: {}".format(counters.get("geometry", 0)))
    lines.append("  局部簇数量    : {}（不含根集合）".format(counters.get("clusters", 0)))
    lines.append("  实例分支数量  : {}".format(counters.get("branches", 0)))
    lines.append("  异常体块数    : {}".format(counters.get("anomalies", 0)))
    lines.append("  安全候选数    : {}".format(counters.get("candidates", 0)))
    lines.append("  被布尔引用数  : {}".format(counters.get("protected", 0)))
    lines.append("  需人工检查数  : {}".format(counters.get("manual", 0)))
    lines.append("  保留（巨型）  : {}".format(counters.get("retained", 0)))
    lines.append("  无法确定归属数: {}".format(counters.get("unknown", 0)))
    lines.append("  局部尺寸中位数: {}    巨型阈值: {}".format(
        format_number(result.get("scene_size_median")), format_number(result.get("giant_limit"))))
    lines.append("")

    lines.append("--- 三、异常对象完整清单（按档位排序）---")
    lines.append("  说明：A 可清理 / B 布尔引用保护 / C 需人工检查 / E 保留 / U 无法确定归属")
    anomalies = (result or {}).get("anomalies") or []
    if not anomalies:
        lines.append("  （无）")
    for index, item in enumerate(anomalies, 1):
        lines.extend(_anomaly_block(item, index))
        lines.append("")
    lines.append("")

    lines.append("--- 四、布尔引用关系 ---")
    references = (result or {}).get("references") or {}
    lines.append("  被引用的切割体 {} 个；下列每一行都是「谁引用了谁」".format(len(references)))
    for name in sorted(references):
        hosts = references[name]
        host_names = sorted(set(item["host"] for item in hosts))
        lines.append("  {} <- {} 个宿主: {}".format(
            name, len(host_names), ", ".join(host_names)))
        for host in hosts:
            lines.append("        宿主 {} 的修改器 {}（{}）".format(
                host["host"], host["modifier"], host["operation"]))
    lines.append("")

    lines.append("--- 五、D 档：原本就指向空对象的布尔修改器（只报告，不清理）---")
    empty_rows = (result or {}).get("empty_targets") or []
    if not empty_rows:
        lines.append("  （无）")
    for row in empty_rows:
        lines.append("  {} 的修改器 {}（{}）：{}".format(
            row["host"], row["modifier"], row["operation"], row["kind"]))
    lines.append("")

    lines.append("--- 六、安全候选（A 档，唯一允许自动删除的一档）---")
    candidates = (result or {}).get("candidates") or []
    if not candidates:
        lines.append("  （无）")
    for name in candidates:
        lines.append("  {}".format(name))
    lines.append("")

    lines.append("--- 七、跳过 / 受保护对象及原因 ---")
    skipped = [item for item in anomalies if item["status"] != STATUS_CANDIDATE]
    if not skipped:
        lines.append("  （无）")
    for item in skipped:
        lines.append("  [{}{}] {}  原因: {}".format(
            "B" if item["status"] == STATUS_BOOLEAN else item["status"],
            "", item["name"], "；".join(item["reasons"]) or "-"))
    lines.append("")

    lines.append("--- 八、实际删除记录 ---")
    deleted = (result or {}).get("deleted") or []
    if not deleted:
        lines.append("  （本次没有删除任何对象）")
    for item in deleted:
        lines.append("  {}  坐标 {}  集合 {}  原因 {}".format(
            item.get("name"), format_vector(item.get("loc") or (0, 0, 0)),
            ", ".join(item.get("collections") or ()) or "(无集合)",
            item.get("reason") or ""))
    lines.append("")

    lines.append("--- 九、备份路径与执行结果 ---")
    lines.append("  备份文件      : {}".format((result or {}).get("backup") or "(本次未备份)"))
    lines.append("  执行结果      : {}".format(
        (result or {}).get("outcome") or "仅扫描，未修改场景"))
    for line in (extra or ()):
        lines.append("  {}".format(line))
    lines.append("")
    lines.append("说明：本插件原本没有 DeepSeek / API 接口，这个功能纯本地实现，"
                 "API 不可用时也能完整工作。")
    return lines


def cleanup_lines(deleted, blocked, backup, skipped_names):
    """清理结果的补充行（纯函数）。"""
    lines = [
        "删除成功 {} 个".format(len(deleted)),
        "执行前复查被挡下 {} 个{}".format(
            len(blocked), ("：" + ", ".join(skipped_names[:8])) if skipped_names else ""),
        "备份 {}".format(backup or "(未备份)"),
    ]
    return lines


# ------------------------------------------------------------- 纯函数层结束


# ----------------------------------------------------------------- 状态缓存

#: 最近一次扫描结果（面板与预览弹窗都从这里读）
LAST_SCAN = {}

#: 预览里被用户取消勾选的候选（预览弹窗的勾选框写这里）
EXCLUDED = set()


def name_keywords(name):
    """名字是否含刀具 / 布尔特征（纯函数之外的小工具，仍不碰 bpy）。"""
    text = (name or "").lower()
    return any(token in text for token in STRAY_NAME_KEYWORDS)


# --------------------------------------------------------------- bpy 适配层


def _object_record(obj, in_view_layer):
    """把一个 bpy 物体摊平成普通 dict（适配层）。"""
    name = getattr(obj, "name", "") or "?"
    try:
        matrix = tuple(float(value) for row in obj.matrix_world for value in row)
    except Exception:
        matrix = matrix_identity()
    kind = getattr(obj, "type", "?")
    if kind in GEOMETRY_TYPES:
        center, size = _bbox_center_size(obj, matrix)
    else:
        center = (matrix[3], matrix[7], matrix[11])
        size = (0.0, 0.0, 0.0)
    hidden = False
    try:
        if in_view_layer:
            hidden = bool(obj.hide_get())
    except Exception:
        hidden = False
    hidden = bool(hidden or getattr(obj, "hide_viewport", False))
    try:
        collections = [item.name for item in obj.users_collection]
    except Exception:
        collections = []
    try:
        data_users = int(getattr(getattr(obj, "data", None), "users", 0) or 0)
    except Exception:
        data_users = 0
    instance_collection = None
    if kind == 'EMPTY':
        try:
            if obj.instance_collection is not None:
                instance_collection = obj.instance_collection.name
        except Exception:
            instance_collection = None
    return {
        "name": name,
        "type": kind,
        "hidden": hidden,
        "wire": getattr(obj, "display_type", "") == 'WIRE',
        "display": getattr(obj, "display_type", "") or "",
        "matrix": matrix,
        "center": center,
        "size": size,
        "collections": collections,
        "children": [item.name for item in getattr(obj, "children", ()) or ()],
        "parent": getattr(getattr(obj, "parent", None), "name", None),
        "data_users": data_users,
        "library": getattr(obj, "library", None) is not None,
        "instance_collection": instance_collection,
        "name_match": name_keywords(name),
        "instances": [],
    }


def _bbox_center_size(obj, matrix):
    """世界坐标下的包围盒中心与尺寸（适配层）。

    优先用 ``obj.bound_box``（真实场景里它总是有效的）。刚用 ``bpy.data`` 建出来、
    还没走过求值的物体 ``bound_box`` 会是全零，这时退化成拿顶点坐标算一遍
    （只在顶点数不多时做，避免在大网格上把扫描拖慢）。
    """
    corners = []
    try:
        corners = [tuple(corner) for corner in obj.bound_box]
    except Exception:
        corners = []
    if not corners or all(all(abs(value) < 1e-9 for value in corner) for corner in corners):
        corners = _vertex_corners(obj)
    if not corners:
        return (matrix[3], matrix[7], matrix[11]), (0.0, 0.0, 0.0)
    xs = []
    ys = []
    zs = []
    for corner in corners:
        point = point_apply(matrix, corner)
        xs.append(point[0])
        ys.append(point[1])
        zs.append(point[2])
    return (
        ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0, (min(zs) + max(zs)) / 2.0),
        (max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)),
    )


def _vertex_corners(obj, limit=4096):
    """退化时用顶点坐标拼一个局部包围盒的 8 个角（只在顶点不多时做）。"""
    vertices = getattr(getattr(obj, "data", None), "vertices", None)
    if vertices is None:
        return []
    try:
        count = len(vertices)
    except Exception:
        return []
    if count == 0 or count > limit:
        return []
    xs = []
    ys = []
    zs = []
    for vertex in vertices:
        co = vertex.co
        xs.append(co[0])
        ys.append(co[1])
        zs.append(co[2])
    low = (min(xs), min(ys), min(zs))
    high = (max(xs), max(ys), max(zs))
    return [(x, y, z) for x in (low[0], high[0])
            for y in (low[1], high[1]) for z in (low[2], high[2])]


def collect_scene(context=None):
    """把整个场景摊平成普通数据结构（适配层，只读）。"""
    context = context or bpy.context
    in_view_layer = set()
    try:
        in_view_layer = set(obj.name for obj in context.view_layer.objects if obj)
    except Exception:
        in_view_layer = set()

    records = {}
    for obj in list(bpy.data.objects):
        record = _object_record(obj, obj.name in in_view_layer)
        records[record["name"]] = record

    # 集合树（含场景根集合）
    collections = {}
    children_of = {}
    for collection in list(bpy.data.collections):
        collections[collection.name] = {
            "objects": [obj.name for obj in collection.objects],
            "children": [item.name for item in collection.children],
            "parent": None,
        }
        for item in collection.children:
            children_of.setdefault(item.name, collection.name)
    for name in collections:
        collections[name]["parent"] = children_of.get(name)
    try:
        master = context.scene.collection
    except Exception:
        master = None
    if master is not None and master.name not in collections:
        collections[master.name] = {
            "objects": [obj.name for obj in master.objects],
            "children": [item.name for item in master.children],
            "parent": None,
        }

    # 实例空物体 -> 源集合
    instances = {}
    for name, record in records.items():
        if record["instance_collection"]:
            instances[name] = record["instance_collection"]
    for empty_name, collection_name in instances.items():
        record = records.get(empty_name)
        collection = collections.get(collection_name)
        if record is None or collection is None:
            continue
        for member in subtree_objects(collections, collection_name):
            member_record = records.get(member)
            if member_record is not None:
                member_record["instances"].append(empty_name)

    # 布尔修改器（一次遍历，同时覆盖 OBJECT 与 COLLECTION 两种操作数）
    modifier_rows = []
    for obj in list(bpy.data.objects):
        for modifier in getattr(obj, "modifiers", ()) or ():
            if getattr(modifier, "type", "") != 'BOOLEAN':
                continue
            operand_type = getattr(modifier, "operand_type", 'OBJECT')
            target = None
            collection_objects = []
            if operand_type == 'COLLECTION':
                collection = getattr(modifier, "collection", None)
                if collection is not None:
                    collection_objects = [item.name for item in collection.objects]
            else:
                single = getattr(modifier, "object", None)
                target = single.name if single is not None else None
            modifier_rows.append({
                "host": obj.name,
                "modifier": getattr(modifier, "name", "?"),
                "operation": getattr(modifier, "operation", "?"),
                "operand_type": operand_type,
                "object": target,
                "collection_objects": collection_objects,
            })

    return {
        "records": records,
        "collections": collections,
        "instances": instances,
        "modifier_rows": modifier_rows,
    }


def scan(context=None):
    """扫描整场并缓存结果（只读，不修改场景）。"""
    context = context or bpy.context
    started = time.time()
    snapshot = collect_scene(context)
    elapsed = time.time() - started
    linked = len([1 for record in snapshot["records"].values() if record["library"]])
    meta = {
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "blender": bpy.app.version_string,
        "addon": getattr(_module_version(), "version_text", ""),
        "filepath": bpy.data.filepath or "",
        "linked": linked,
    }
    result = analyze(snapshot["records"], snapshot["collections"],
                     snapshot["instances"], snapshot["modifier_rows"],
                     elapsed=elapsed, meta=meta)
    result["scan_seconds"] = elapsed
    LAST_SCAN.clear()
    LAST_SCAN.update(result)
    EXCLUDED.clear()
    return result


def _module_version():
    """插件版本文本（给报告抬头用）。"""
    try:
        from . import bl_info
        parts = bl_info.get("version") or ()
        _module_version.version_text = ".".join(str(part) for part in parts)
    except Exception:
        _module_version.version_text = ""
    return _module_version


_module_version.version_text = ""


def report_directory():
    """报告落点：当前 .blend 所在目录，没有就用 %TEMP%。"""
    path = bpy.data.filepath
    if path:
        folder = os.path.dirname(os.path.abspath(path))
        if folder and os.path.isdir(folder):
            return folder, ""
    import tempfile
    return tempfile.gettempdir(), "当前文件未保存，报告写到临时目录"


def write_report(result, title="扫描报告", extra=None):
    """把报告写成 UTF-8 文本，返回 ``(路径, 说明)``。"""
    folder, note = report_directory()
    stamp = report_stamp()
    target = os.path.join(folder, report_file_name(stamp))
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(
            folder, "{}{}-{}.txt".format(REPORT_PREFIX, stamp, suffix))
        suffix += 1
    lines = report_lines(result, title=title, extra=extra)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines))
        handle.write("\n")
    return target, note


# --------------------------------------------------------------------- 算符


def _preview_summary(result):
    """弹窗 / 面板共用的一行摘要。"""
    counters = preview_counters(result)
    return ("对象 {} 异常 {} 候选 {} 布尔保护 {} 需人工 {} 无法归属 {}".format(
        counters["total"], counters["anomalies"], counters["candidates"],
        counters["protected"], counters["manual"], counters["unknown"]))


class HHZ_OT_locate_stray_block(bpy.types.Operator):
    """定位一个异常体块：选中它并用 view3d.view_selected 框住。

    会**改当前选择**（取消其它选择、选中这一个），这一点在面板与预览里都写明了。
    """

    bl_idname = "hhz.locate_stray_block"
    bl_label = "定位"
    bl_description = "选中这个对象并让 3D 视口框住它（会改变当前选择）"
    bl_options = {'REGISTER', 'UNDO'}

    name: StringProperty(name="对象名", default="")

    def execute(self, context):
        target = bpy.data.objects.get(self.name)
        if target is None:
            self.report({'WARNING'}, "找不到对象「{}」（可能已被删除）".format(self.name))
            return {'CANCELLED'}
        try:
            for obj in list(getattr(context, "selected_objects", ()) or ()):
                obj.select_set(False)
        except Exception:
            pass
        try:
            target.hide_set(False)
        except Exception:
            pass
        try:
            target.select_set(True)
            context.view_layer.objects.active = target
        except Exception as error:
            self.report({'WARNING'}, "选中失败：{}".format(error))
            return {'CANCELLED'}
        area, region = _largest_view3d(context)
        if area is None:
            self.report({'WARNING'}, "已选中「{}」，但当前没有 3D 视口可框选".format(self.name))
            return {'FINISHED'}
        try:
            with context.temp_override(area=area, region=region):
                bpy.ops.view3d.view_selected()
        except Exception as error:
            self.report({'WARNING'}, "已选中「{}」，框选失败：{}".format(self.name, error))
        return {'FINISHED'}


def _largest_view3d(context):
    """找当前窗口里面积最大的 3D 视口 ``(area, region)``。"""
    window_manager = getattr(context, "window_manager", None)
    windows = list(getattr(window_manager, "windows", ()) or ()) if window_manager else []
    window = getattr(context, "window", None)
    if window is not None and window not in windows:
        windows.insert(0, window)
    best = None
    for item in windows:
        screen = getattr(item, "screen", None)
        if screen is None:
            continue
        for area in screen.areas:
            if getattr(area, "type", "") != 'VIEW_3D':
                continue
            region = None
            for candidate in area.regions:
                if getattr(candidate, "type", "") == 'WINDOW':
                    region = candidate
                    break
            size = getattr(area, "width", 0) * getattr(area, "height", 0)
            if best is None or size > best[0]:
                best = (size, area, region)
    if best is None:
        return None, None
    return best[1], best[2]


class HHZ_OT_scan_stray_blocks(bpy.types.Operator):
    """扫描并清理游离体块：先扫描（只读）→ 预览弹窗 → 用户确认后才清理。

    预览弹窗里每个异常对象都列出：名称、所属集合、世界坐标、包围盒尺寸、
    隐藏状态、是否 WIRE、被多少布尔修改器引用、宿主名称、判定原因、建议处理方式，
    外加一个「定位」小按钮。**被布尔引用的对象在 UI 上不提供删除选项。**
    """

    bl_idname = "hhz.scan_stray_blocks"
    bl_label = "扫描并清理游离体块"
    bl_description = (
        "按局部空间聚类扫描游离体块（默认只扫描不改场景）："
        "逐个实例展开集合实例的变换，用中位数与 MAD 找异常值，"
        "并遍历全部布尔修改器保护被引用的刀具；结果先在弹窗里预览，"
        "**勾选「执行安全清理」再点确定**才动手（先另存备份，再删除，可 Ctrl+Z）"
    )
    bl_options = {'REGISTER', 'UNDO'}

    show_preview: BoolProperty(
        name="显示预览",
        description="扫描完成后弹出结果预览",
        default=True,
        options={'HIDDEN'},
    )
    confirmed: BoolProperty(
        name="执行安全清理",
        description=(
            "勾上并点确定才会真的删除 A 档安全候选。"
            "删除前会自动另存一份独立备份，备份校验通过才动手；"
            "不勾就只是扫描 + 写报告，场景一个字节都不改"
        ),
        default=False,
    )

    def draw(self, context):
        """预览弹窗正文（draw 里绝不能把异常抛给 Blender）。"""
        try:
            layout = self.layout
            result = LAST_SCAN
            if not result:
                layout.label(text="还没有扫描结果，请先点「扫描并清理游离体块」", icon='INFO')
                return
            counters = preview_counters(result)
            box = layout.box()
            box.label(text="扫描对象总数 {}  异常体块 {}  安全候选 {}".format(
                counters["total"], counters["anomalies"], counters["candidates"]))
            box.label(text="被布尔引用 {}  需人工检查 {}  无法确定归属 {}  保留 {}".format(
                counters["protected"], counters["manual"], counters["unknown"],
                counters["retained"]))
            box.label(text="扫描耗时 {:.3f} 秒  空布尔修改器 {} 个（只报告）".format(
                float(result.get("elapsed") or 0.0), counters["empty_boolean"]))
            layout.label(text="「定位」会改当前选择：取消其它选择并选中该对象", icon='INFO')
            layout.label(text="被布尔引用的对象不提供删除选项", icon='LOCKED')
            rows = preview_rows(result)
            for row in rows:
                column = layout.column(align=True)
                head = column.row(align=True)
                head.label(text="[{}] {}".format(row["status"], row["name"]),
                           icon='TRASH' if row["deletable"] else 'LOCKED')
                button = head.operator("hhz.locate_stray_block", text="", icon='VIEWZOOM')
                button.name = row["name"]
                column.label(text="    集合 {}  坐标 {}  尺寸 {}".format(
                    row["collections"], row["loc"], row["size"]))
                column.label(text="    隐藏 {}  WIRE {}  布尔引用 {} 个  宿主 {}".format(
                    row["hidden"], row["wire"], row["reference_count"], row["hosts"]))
                column.label(text="    原因 {}".format(row["reasons"]))
                column.label(text="    建议 {}".format(row["suggestion"]))
            total = len(result.get("anomalies") or ())
            if total > len(rows):
                layout.label(text="…… 还有 {} 个，完整清单见扫描报告".format(total - len(rows)),
                             icon='INFO')
            layout.separator()
            if counters["candidates"]:
                layout.prop(self, "confirmed")
                layout.label(text="确认后只会删除 {} 个安全候选（先另存备份）".format(
                    counters["candidates"]), icon='CHECKMARK')
            else:
                layout.label(text="本次没有可自动清理的候选，确定只会写入报告", icon='INFO')
        except Exception as error:
            try:
                self.layout.label(text="预览画不出来：{}".format(error), icon='ERROR')
            except Exception:
                pass

    def invoke(self, context, event):
        """点按钮：先扫描（只读），再弹预览。"""
        if self.show_preview:
            outcome = _run_scan(context, self)
            if outcome is None:
                return {'CANCELLED'}
            return context.window_manager.invoke_props_dialog(self, width=760)
        return self.execute(context)

    def execute(self, context):
        """弹窗点确定 / 面板直接执行：先扫描；勾了「执行安全清理」才真的清理。"""
        result = _run_scan(context, self)
        if result is None:
            return {'CANCELLED'}
        counters = preview_counters(result)
        self.report({'INFO'}, "{}；报告：{}".format(
            _preview_summary(result), result.get("report_path") or ""))
        if not counters["candidates"]:
            self.report({'INFO'}, "本次没有可自动清理的候选，场景未修改")
        elif not self.confirmed:
            self.report({'INFO'}, "有 {} 个安全候选；勾选「执行安全清理」并点确定才会删除".format(
                counters["candidates"]))
        else:
            if not perform_cleanup(context, self):
                return {'CANCELLED'}
        try:
            compat.tag_redraw(context)
        except Exception:
            pass
        return {'FINISHED'}


def _run_scan(context, operator):
    """扫描 + 写报告（面板与算符共用）。"""
    try:
        result = scan(context)
    except Exception as error:
        operator.report({'ERROR'}, "扫描失败：{}".format(error))
        return None
    try:
        path, note = write_report(result, title="扫描报告")
        result["report_path"] = path
        result["report_note"] = note
    except Exception as error:
        result["report_path"] = ""
        result["report_note"] = "报告写入失败：{}".format(error)
        operator.report({'WARNING'}, result["report_note"])
    try:
        compat.tag_redraw(context)
    except Exception:
        pass
    return result


def perform_cleanup(context, operator):
    """执行安全清理：先备份、再复查、只删 A 档候选。返回是否真的跑完。

    为什么删除走 ``bpy.data.objects.remove(..., do_unlink=True)`` 而不是
    ``bpy.ops.object.delete``：

    * 后者需要一个「有选中物体 + 正确区域」的上下文，后台 / 非 3D 视口下容易失败，
      失败时还可能只删一半；``bpy.data.objects.remove`` 不依赖任何上下文；
    * 后者会顺手清空选择、触发一次删除事件，可能连带改到别的状态；
    * 撤销能力两者一样：Blender 的撤销是**全局状态快照**，调用它的算符带
      ``'UNDO'``（本算符是 ``{'REGISTER', 'UNDO'}``），Ctrl+Z 能整体回到删除前。
    """
    if not LAST_SCAN:
        operator.report({'ERROR'}, "还没有扫描结果，请先点「扫描并清理游离体块」")
        return False
    if not bpy.data.filepath:
        operator.report({'ERROR'},
                        "当前文件还没保存：请先保存 .blend，再执行清理（备份要写到文件旁边）")
        return False
    result = LAST_SCAN
    previewed = [name for name in candidate_names(result) if name not in EXCLUDED]
    if not previewed:
        operator.report({'INFO'}, "本次没有安全候选，未做任何修改")
        return True

    backup, problem = backup_current_file()
    if not backup:
        operator.report({'ERROR'}, "备份失败，已中止（没有删除任何对象）：{}".format(problem))
        return False

    # 复查：重新扫描一遍，只删「预览里是候选、复查里仍然是候选」的对象
    try:
        fresh = scan(context)
    except Exception as error:
        operator.report({'ERROR'}, "执行前复查失败，已中止：{}".format(error))
        return False
    fresh_candidates = set(candidate_names(fresh))
    allowed = [name for name in previewed if name in fresh_candidates]
    blocked = [name for name in previewed if name not in fresh_candidates]

    details = []
    deleted = []
    for name in allowed:
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        entry = _anomaly_by_name(fresh, name)
        details.append({
            "name": name,
            "loc": entry["loc"] if entry else (0.0, 0.0, 0.0),
            "collections": entry["collections"] if entry else [],
            "reason": "；".join(entry["reasons"]) if entry else "",
        })
        try:
            bpy.data.objects.remove(obj, do_unlink=True)
            deleted.append(details[-1])
        except Exception as error:
            details[-1]["reason"] = "{}（删除失败：{}）".format(details[-1]["reason"], error)
    still_there = [item["name"] for item in details
                   if bpy.data.objects.get(item["name"]) is not None]

    result["deleted"] = deleted
    result["backup"] = backup
    result["outcome"] = "已删除 {} 个安全候选".format(len(deleted))
    extra = cleanup_lines(deleted, blocked, backup, blocked)
    extra.append("删除后仍存在 {} 个（失败）".format(len(still_there)))
    try:
        path, note = write_report(result, title="清理报告", extra=extra)
        result["report_path"] = path
    except Exception as error:
        operator.report({'WARNING'}, "清理报告写入失败：{}".format(error))
    for item in details:
        if item["name"] not in still_there:
            print("[场景维护] 已删除 {}".format(item["name"]))
    operator.report({'INFO'}, "已删除 {} 个，备份 {}{}".format(
        len(deleted), backup,
        ("；复查挡下 {}".format(len(blocked))) if blocked else ""))
    return True


def _anomaly_by_name(result, name):
    """从扫描结果里取某个物体的异常条目。"""
    for item in (result or {}).get("anomalies") or ():
        if item["name"] == name:
            return item
    return None


def backup_current_file():
    """另存一份独立备份，返回 ``(路径, 问题说明)``。

    三条硬性校验：备份路径与源文件**不是同一个物理路径**（Junction 判据）、
    文件真实存在、大小 > 0。任何一条不满足都算备份失败，调用方必须中止。
    """
    source = bpy.data.filepath
    if not source:
        return "", "当前文件未保存"
    source_abs = os.path.abspath(source)
    folder = os.path.dirname(source_abs)
    stem = os.path.splitext(os.path.basename(source_abs))[0]
    stamp = report_stamp()
    target = os.path.join(folder, "{}{}{}.blend".format(stem, BACKUP_SUFFIX, stamp))
    suffix = 1
    while os.path.exists(target):
        target = os.path.join(
            folder, "{}{}{}-{}.blend".format(stem, BACKUP_SUFFIX, stamp, suffix))
        suffix += 1
    if os.path.abspath(target) == source_abs:
        return "", "备份路径与源文件是同一个路径，已中止"
    try:
        bpy.ops.wm.save_as_mainfile(filepath=target, copy=True)
    except Exception as error:
        return "", "另存备份时出错：{}".format(error)
    if not os.path.isfile(target):
        return "", "备份文件不存在"
    if os.path.getsize(target) <= 0:
        return "", "备份文件大小为 0"
    return target, ""


class HHZ_PT_stray(bpy.types.Panel):
    """N 面板 ▸ 场景维护：只放一个主按钮。

    顶层面板（不用 ``bl_parent_id``）：侧栏 N 面板不保证绘制子面板。
    """

    bl_idname = "HHZ_PT_stray"
    bl_label = "场景维护"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = compat.ADDON_NAME

    @classmethod
    def poll(cls, context):
        return pages.is_active(context, pages.PAGE_MODELING)

    def draw(self, context):
        try:
            layout = self.layout
            layout.operator("hhz.scan_stray_blocks", icon='VIEWZOOM')
            result = LAST_SCAN
            if not result:
                layout.label(text="默认只扫描不改场景", icon='INFO')
                return
            counters = preview_counters(result)
            layout.label(text="上次扫描：对象 {} 异常 {} 候选 {}".format(
                counters["total"], counters["anomalies"], counters["candidates"]),
                icon='INFO')
            layout.label(text="布尔保护 {}  需人工 {}  无法归属 {}".format(
                counters["protected"], counters["manual"], counters["unknown"]),
                icon='INFO')
            if counters["candidates"]:
                layout.label(text="有 {} 个安全候选：点上面的按钮，在预览里勾选确认".format(
                    counters["candidates"]), icon='CHECKMARK')
            if result.get("report_path"):
                layout.label(text="报告已写入当前 .blend 所在目录", icon='TEXT')
        except Exception as error:
            self.layout.label(text="场景维护面板画不出来：{}".format(error), icon='ERROR')


CLASSES = (HHZ_OT_locate_stray_block, HHZ_OT_scan_stray_blocks, HHZ_PT_stray)

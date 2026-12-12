# SPDX-License-Identifier: GPL-3.0-or-later
"""红红子lab (REDKO_LAB) Blender 插件（4.0 ~ 最新版通用）

功能：
    1. 一键删除选中物体的所有材质
    2. 一键应用选中物体的所有修改器
    3. 一键删除选中物体的所有修改器
    4. 一键楼梯：体块整成 0.3 宽 × 0.2 高（长度不变）+ 相对偏移阵列，
       鼠标移动换方向、滚轮改节数、左键确认
    5. 一键翻面：把选中网格的所有面整体翻转（多用户网格先复制成单用户）
    6. 检测是否有反面：只读检查，闭合网格用有符号体积判定、非闭合只报「疑似」
    7. 一键查看面朝向：切换当前屏幕里所有 3D 视口的面朝向叠加层（朝外蓝 / 朝内红）
    8. 一键选中当前相机：选中当前视角正在使用的那台相机（相机视角下取该视口的相机，
       否则取场景活动相机；只改选择，不改数据）
    9. 一键隐藏组里的所有刀具：刀具 = 被布尔修改器引用的物体（优先），其次线框显示且
       名字像刀具的物体，两者都没命中才仅按名字推断；按偏好设置 / 选中物体 / 当前集合
       三种目标（饼菜单项不传参数，走「按偏好设置」），只调 hide_set 隐藏，
       不改显示类型、不删物体、不动修改器（恢复用 Alt+H）
       9b. 一键把刀具变回正常物体：**同一套刀具判据**，把识别出的刀具改成实体显示
       （TEXTURED）、关掉线框、取消隐藏、允许渲染（hide_render = False，相机可渲染）；
       不应用也不改布尔修改器、不删物体、不改选择、不动材质。刀具所在集合自己被设为
       不渲染时如实报告、不擅自改集合设置
    10. 主题颜色：**按钮底色 / 文字与图标 / 边框 / 选中态** 分开设置，
       外加时间线当前帧色、图标颜色、3 套配色预设
       （马拉松 建模 低干扰 / 马拉松 浅灰卡 / 死亡搁浅），以及**自定义配色**存取
    11. 字体设置：界面缩放、DPI、自定义界面字体 / 等宽字体、抗锯齿、hinting、线条宽度
    12. 页面布局：把工作区与区域划分存成快照，在新文件里一键还原（也可存成启动布局）
    13. 拖动调整本插件面板在 N 面板里的先后顺序
    14. 打开 Blender 自动切英文输入法（仅 Windows，尽力而为；失败只打印一行说明）
    15. 跨版本迁移（2.24.0）：4.0 侧导出 JSON 迁移包，5.2 侧逐项重建
       （已启用插件 / 键位 / 界面偏好 / 主题 / 本插件偏好），每项如实报告
       已应用 / 跳过 / 失败；两侧都能一键「恢复出厂启动布局」。
       偏好设置文件不能跨大版本直拷，这里只做语义迁移
    16. 场景维护（2.25.0）：N 面板 ▸ 建模页 ▸「场景维护」区域，**两个**按钮
       「扫描并清理游离体块」与「应用宿主布尔并删除刀具」。点第一个 → 扫描（只读，
       默认不改场景）→ 结果预览弹窗
       → 用户明确确认后才执行安全清理。判据是**局部空间聚类**（所属集合 / 实例分支 /
       局部资产为基准，包围盒中心 + 尺寸，距离中位数 + MAD），不是「坐标 > 1000」；
       集合实例逐实例展开变换。删除前遍历**全部**布尔修改器（OBJECT 与 COLLECTION
       两种操作数）做引用保护：被引用的刀具、有子级、共享依赖、归属不确定的一律不删；
       执行前先另存独立备份，备份校验通过才动手，算符带 UNDO 可 Ctrl+Z。
       **纯本地实现：本插件原本没有 DeepSeek / API 接口，所以 API 不可用时也能完整工作**
    17. 应用宿主布尔并删除刀具（2.26.0）：同一个「场景维护」面板里**与 16 并列**的第二个
       按钮。预览里**逐行勾选** B 档刀具 → 对每颗勾选的刀具：**先应用它宿主的布尔
       修改器，再删这颗刀具**，执行前**重新扫一遍引用表**，并先另存备份。
       宿主网格数据多用户 / 带形态键 / 不是网格 → 跳过并记录原因（**绝不 Make Local**）；
       **只要有宿主没应用成功，这颗刀具一律保留**（不留断引用）；宿主身上引用别的刀具的
       布尔原样保留。被集合实例引用的宿主**照常处理**，但确认框里红色点名警告、
       报告里单独列出受影响的实例集合。算符带 UNDO，可 Ctrl+Z
       报告从 2.26.0 起落在 `<.blend 目录>/redkolab_reports/`（自动轮转只留最近 10 份，
       另存一份 latest.txt），不再堆在 .blend 所在文件夹里
    18. 无效刀具的无影响证明（2.27.0，**并进 16 的第一个按钮**，面板仍只有两个按钮）：
        「飞离宿主很远」与「没有作用在宿主表面上」的刀具可以一键清掉，判据是**实测**
        而不是猜 —— 对每颗被布尔引用的刀具、它的**每一个**宿主：把宿主上引用这颗刀具的
        全部布尔修改器逐个 show_viewport = False → 取宿主求值网格顶点快照 → 恢复 →
        再取一次 → **顶点数 + 排序后逐项坐标（容差 1e-6）+ 面数全部相同** 才算证明
        「对宿主没有任何影响」；这样**删掉它宿主一个顶点都不会变**，所以**不需要烘焙布尔**。
        几何预筛给出可读原因：AABB 不相交记 far、相交但无影响记 no_effect（例如刀具在
        宿主内部空腔里）；包围盒覆盖宿主记 encloses（危险）、能真切到记 affects、
        没证明完记 unknown —— 后三类**一律不清理**。多宿主必须**全部**宿主都无影响。
        无论成败都用 try/finally 还原 show_viewport 并逐个断言已还原。证明为
        far / no_effect 的刀具**并入同一次「执行安全清理」的候选**，预览仍是**同一张表**，
        每行多两列（类别 / 宿主顶点快照）。执行前**重新证明一次**，删除前后对受影响宿主的
        求值网格**再比一次顶点快照**并写进报告。不烘焙、不改宿主网格、不做 Make Local

分页（样式参考插件库里 ZML_LAB 的做法）：
    N 面板里最上面一排「建模 | 工具 | 主题」三个按钮，点了只显示该页的面板：
        建模 —— 上面 1~9 九个一键功能
        工具 —— 饼菜单与快捷键 / 插件设置 / 页面布局 / 面板顺序
        主题 —— 主题颜色 + 字体设置（控件配色、自定义配色、配色预设）

呼出方式：
    * 饼菜单（默认快捷键 Ctrl+E，可在偏好设置里改）—— 共 8 个功能，8 个方位全部填满：
      左 应用所有修改器 / 右 一键翻面 / 下 删除所有材质 / 上 一键楼梯 /
      左上 选中当前相机 / 右上 灰度滤镜 / 左下 删除所有修改器 / 右下 恢复刀具
      （一键隐藏刀具与查看面朝向不占饼菜单槽位，按钮在侧栏 N 面板 ▸ 建模页）
    * 3D 视图 ▸ 侧栏（N）▸ 红红子lab（建模 / 工具 / 主题 三页，每页各有自己的面板）

结构：
    compat.py   跨版本兼容层（上下文覆盖、偏好设置、键位工具）
    pages.py    分页（WindowManager 上的当前页 + 顶部标签条面板）
    stairs.py   一键楼梯（尺寸、方向系数、相对偏移阵列）
    theme.py    主题颜色（控件颜色目标列表、分组、自定义配色、字体、配色预设）
    layout.py   页面布局（抓取 / 还原工作区与区域划分）
    panels.py   N 面板顺序（面板顺序读写、按注册顺序重排自己的面板）
    stray.py    场景维护（游离体块扫描 / 局部聚类 / 布尔引用保护 / 安全清理，2.25.0；
                应用宿主布尔并删除刀具 + 报告子目录与轮转，2.26.0）
    ops.py      功能算符
    ui.py       饼菜单、N 面板、偏好设置
"""

bl_info = {
    "name": "红红子lab (REDKO_LAB)",
    "author": "Red04",
    "version": (2, 27, 0),
    "blender": (4, 0, 0),
    "location": "3D 视图 ▸ 侧栏(N) ▸ 红红子lab（建模 / 工具 / 主题 三页）；饼菜单默认快捷键 Ctrl+E",
    "description": "一键删材质、应用/删除修改器、一键楼梯、一键翻面、反面检测、查看面朝向、隐藏刀具、刀具恢复正常物体；主题控件配色与字体、页面布局、面板顺序；4.0 与 5.2 之间跨版本迁移（导出 JSON / 逐项重建）+ 恢复出厂启动布局（REDKO_LAB）",
    "warning": "",
    "doc_url": "",
    "category": "Object",
}

import bpy

from . import compat, ops, pages, panels, stairs, stray, theme, ui

#: 注册顺序：偏好设置 → 算符 → 界面（分页标签条排在最前）
_classes = (
    ui.HHZ_AddonPreferences,
    ops.HHZ_OT_remove_all_materials,
    ops.HHZ_OT_apply_all_modifiers,
    ops.HHZ_OT_remove_all_modifiers,
    ops.HHZ_OT_flip_normals,
    ops.HHZ_OT_detect_flipped,
    ops.HHZ_OT_hide_cutters,
    ops.HHZ_OT_show_cutters,
    ops.HHZ_OT_toggle_face_orientation,
    ops.HHZ_OT_select_active_camera,
    ops.HHZ_OT_grayscale_filter,
    ops.HHZ_OT_stairs,
    ops.HHZ_OT_open_preferences,
    ops.HHZ_OT_capture_hotkey,
    ops.HHZ_OT_reset_hotkey,
    ops.HHZ_OT_fix_missing_files,
    ops.HHZ_OT_theme_read,
    ops.HHZ_OT_theme_apply_preset,
    ops.HHZ_OT_theme_restore_default,
    ops.HHZ_OT_theme_apply_color,
    ops.HHZ_OT_theme_reapply_preset,
    ops.HHZ_OT_theme_apply_global,
    ops.HHZ_OT_theme_part_load,
    ops.HHZ_OT_theme_auto_contrast,
    ops.HHZ_OT_theme_custom_save,
    ops.HHZ_OT_theme_custom_apply,
    ops.HHZ_OT_theme_custom_delete,
    ops.HHZ_OT_font_pick,
    ops.HHZ_OT_font_restore,
    ops.HHZ_OT_layout_save,
    ops.HHZ_OT_layout_apply,
    ops.HHZ_OT_layout_delete,
    ops.HHZ_OT_layout_save_startup,
    # 2.24.0：跨版本迁移（导出 / 导入）与恢复出厂启动布局，三个都是新类，统一在这里注册
    ops.HHZ_OT_migrate_export,
    ops.HHZ_OT_migrate_import,
    ops.HHZ_OT_reset_startup_layout,
    ops.HHZ_OT_theme_save_preferences,
    ops.HHZ_OT_section_drag,
    ops.HHZ_OT_zml_lab_update,
    # 2.25.0：场景维护（游离体块扫描 / 定位 / 安全清理 + 「场景维护」面板），
    # 全部定义在 stray.py 里，这里只负责注册 —— ops.py / ui.py 一个字没改
    # 2.26.0：属性组必须先于用到它的算符注册（CollectionProperty 的类型要已存在）
    stray.HHZ_PG_stray_pick,
    stray.HHZ_OT_locate_stray_block,
    stray.HHZ_OT_scan_stray_blocks,
    stray.HHZ_OT_apply_boolean_and_delete_cutters,
    ui.HHZ_MT_pie,
    pages.HHZ_PT_pages,
    ui.HHZ_PT_main,
    ui.HHZ_PT_theme,
    ui.HHZ_PT_hotkey,
    ui.HHZ_PT_settings,
    ui.HHZ_PT_order,
    ui.HHZ_PT_layout,
    stray.HHZ_PT_stray,
)


def register():
    pages.register_properties()
    for cls in _classes:
        bpy.utils.register_class(cls)
    # bl_order 是运行时写进面板类的，重启后会丢，所以每次都按偏好设置重新应用
    ui.apply_panel_order()
    # 面板上的「分开设置」要显示当前主题的真实颜色，注册时同步一次
    preferences = compat.get_preferences()
    if preferences is not None:
        ui.load_family_parts(bpy.context, preferences)
    ui.register_keymap()
    # 打开 Blender 自动切英文输入法（仅 Windows；失败只打印一行说明，绝不抛异常）
    ops.register_english_ime()


def unregister():
    # 与注册顺序相反：先撤掉自动英文输入法的 handler 与一次性定时器
    ops.unregister_english_ime()
    ui.unregister_keymap()
    for cls in reversed(_classes):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    pages.unregister_properties()


if __name__ == "__main__":
    register()

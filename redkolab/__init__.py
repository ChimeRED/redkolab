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
    16. 场景维护（2.28.0）：N 面板 ▸ 建模页 ▸「场景维护」区域只有**一个**按钮
       「清理无用刀具」。点一下 = 扫描 → 判定 → **直接删除**：没有二次确认、没有勾选框、
       没有备份文件；算符带 UNDO，删错了 Ctrl+Z 回退；统计不弹窗，只写状态栏 / 面板 / 报告。
       删除集合 = 无用刀具，两类：**A 类**= 没有任何布尔引用 + 隐藏（或 WIRE 线框且名字像刀具）
       + 明显偏离所属局部资产（局部聚类 / MAD / 整支偏离锚点，**不用绝对坐标**）的游离体块；
       **B' 类**= 有布尔引用，但对它的**每一个**宿主都被「快照证明」为完全无影响的飞离刀具
       （把宿主上引用这颗刀具的布尔修改器逐个 show_viewport=False → 取宿主求值网格顶点快照
       → 恢复 → 再取一次 → 顶点数 + 排序后逐项坐标（容差 1e-6）+ 面数全部相同；
       这样删掉它宿主一个顶点都不会变，所以**不需要烘焙布尔**）。任一宿主 affects / encloses /
       unknown、有子级、无归属、库链接 → **一律不删**。只 objects.remove，不烘焙、
       不改宿主网格 / 修改器、不做 Make Local。
       报告落在 `<.blend 目录>/redkolab_reports/`（轮转只留最近 10 份 + latest.txt），
       含「判定依据」小节（每条删除对象属于 A 还是 B' + 证据）。
       **纯本地实现：本插件原本没有 DeepSeek / API 接口，所以 API 不可用时也能完整工作**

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
    "version": (2, 30, 0),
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
    ops.HHZ_OT_arch_pipe,
    ops.HHZ_OT_square_pipe,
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
    # 2.28.0：场景维护只剩**一个**算符「清理无用刀具」（定义在 stray.py 里，
    # 这里只负责注册）—— 2.25.0 的「扫描并清理游离体块」、2.26.0 的
    # 「应用宿主布尔并删除刀具」以及逐行勾选的属性组都已删掉
    stray.HHZ_OT_clean_useless_cutters,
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

# 通用材质 LookDev 检查研究与 SD MCP 实施建议

源码压缩包省略了本文的对照图。可在 [GitHub 上查看图文版](https://github.com/Ayia-Anna/mcp-substance-designer/blob/main/knowledge/pbr-workflows/lookdev-study/README.md)。

范围为单个材质、可平铺材质、资产专用贴图及多层材质。基线为仓库桥接插件 0.4.2、Designer 15.1.3 的内置 PBR Render 和随附 CLI。其他软件依据各自官方资料比较，本次未启动它们。文中的页名、状态名、接口和阈值属于设计建议，现有能力另列。

## 结论与取舍

保留一张九宫格作为入口。默认回答三个问题：贴图数据是否正确，着色器用了什么，换光和换几何后是否稳定。需要额外证据时，按问题增发 2、4 或 6 格的专项页。**一次只改变一个变量，同一页优先使用同一渲染器。** 混合金属、拉丝、清漆可以并存，按需叠加检查。没有查到各平台共同规定的图数、灰值容差或统一的材质合格线。

最先应补的是通道生效报告、统一曝光与同机位 A/B。扩大图数放在其后。最终结论分为贴图数据、离线着色、目标引擎三个范围，任一范围的通过不能替代其他范围。

## 1  从其他工具借鉴什么

| 平台及证据 | 对本项目有用的做法 | 在 MCP 里的落点 |
|---|---|---|
| Unreal Engine | 视口区分最终着色、无光照、细节光照、仅光照与缓冲区可视化。自动曝光会改变观感。[视口](https://dev.epicgames.com/documentation/unreal-engine/viewport-modes-in-unreal-engine) · [曝光](https://dev.epicgames.com/documentation/unreal-engine/auto-exposure-in-unreal-engine?lang=en-US) | 先看 Base Color 和着色结果，再分离照明与高光。比较时锁曝光、后处理和视角。引擎里复核 World Normal 与导入通道。 |
| Unreal 高级着色 | 各向异性依赖切线和平台质量档。传统 Subsurface Profile 使用屏幕空间路径，Metallic 插槽在该着色模型中另有用途。[材质输入](https://dev.epicgames.com/documentation/unreal-engine/material-inputs-in-unreal-engine?lang=en-US) · [Subsurface Profile](https://dev.epicgames.com/documentation/unreal-engine/subsurface-profile-shading-model-in-unreal-engine?lang=en-US) | 输出声明目标着色模型和渲染路径。不要把 UE 传统模型的限制套给 Substrate 或其他渲染器。 |
| Substance 3D Painter | 旋转环境会移动光照，背景模糊和可见度只影响显示。单独查看数据通道时关闭颜色管理。校验器分开处理暗反照率和金属反射范围。[环境](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/interface/display-settings/environment-settings) · [色彩](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/features/color-management/color-management) · [PBR Validate](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/effects/filters/advanced-filters/pbr-validate) | 分开设置光源、背景、显示变换。阈值可配置，按区域生成检查遮罩，绝不把校验层写进资产。 |
| Painter 导出 | 输出模板可重组通道、转换法线和工作流。SSS 需要遮罩和尺度设置。[导出](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/export/output-templates/creating-export-presets) · [SSS](https://experienceleague.adobe.com/en/docs/substance-3d-painter/using/features/subsurface-scattering/enabling-subsurface-in-a-project) | 分别验证图内数据与导出后重新导入的数据。记录由谁合并高度和法线，避免重复增强。 |
| Designer | 原生节点支持球、面、柱，附带多种渲染输出及独立控制。校验节点提供可视化提示。[PBR Render](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/substance-graphs/nodes-reference-for-substance-graphs/node-library/material-filters/pbr-utilities/pbr-render) · [联合校验](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/substance-graphs/nodes-reference-for-substance-graphs/node-library/material-filters/pbr-utilities/pbr-basecolor-metallic-validate) | 用同一次计算取多个输出，减少重复渲染。定制几何需另一条路径。 |
| Blender | 材质预览和场景灯光可以分开。渲染层可拆分直射、间接等贡献，显示变换会改变高光与对比。[视口](https://docs.blender.org/manual/en/5.0/editors/3dview/display/shading.html) · [Passes](https://docs.blender.org/manual/en/latest/render/layers/passes.html) · [显示变换](https://docs.blender.org/manual/en/5.0/render/color_management/displays_views.html) | 记录使用的世界、视图变换、曝光。跨渲染器比较趋势，像素回归只在固定后端和配置下做。 |
| Blender Principled | 各向异性的参考方向随着色器定义而变，散射半径有通道差异，法线贴图依赖正确的 UV 切线。[Principled](https://docs.blender.org/manual/en/5.0/render/shader_nodes/shader/principled.html) · [Normal Map](https://docs.blender.org/manual/ko/5.0/render/shader_nodes/displacement/normal_map.html) | 用有方向标记的标准样件校对，禁止把同名角度直接搬到另一实现。 |
| Unity Look Dev | HDRP 用 IBL 测不同环境，旧版 Look Dev 提供同步分屏与独立解锁。[HDRP 7.4](https://docs.unity3d.com/cn/Packages/com.unity.render-pipelines.high-definition@7.4/manual/Look-Dev.html) · [2019.3 对照设计](https://docs.unity3d.com/ru/2019.3/Manual/LookDevControlPanel.html) | 借鉴同步机位和单变量切换。历史交互仅作设计参考。 |
| Arnold | 灯组可分开调整贡献，观察单组对输出的影响。[Light Mixer](https://help.autodesk.com/cloudhelp/ENU/AR-Core/files/ac-post-processing/arnold_core_ac_light_mixer_html.html) | 在 SD 里用固定补光、主光方向变化复现诊断意图。只有真正的独立灯组才能称为灯组 AOV。 |
| Godot | 标准材质涉及 ORM、Y+ 法线、切线方向与渲染器限制。粗糙度限制可缓解法线导致的远距离高光闪烁。[材质](https://docs.godotengine.org/en/stable/tutorials/3d/standard_material_3d.html) · [抗锯齿](https://docs.godotengine.org/en/4.3/tutorials/3d/3d_antialiasing.html) | 专门检查打包顺序、绿色通道、Forward+ 等目标路径；远景和运动验证放到目标运行时。 |
| Marmoset 与 Khronos | 标量贴图取哪个分量、是否乘系数都会改变有效参数。glTF 各向异性使用切线空间方向和强度。[Toolbag](https://docs.marmoset.co/docs/metalness/) · [glTF 各向异性](https://github.com/KhronosGroup/glTF/blob/main/extensions/2.0/Khronos/KHR_materials_anisotropy/README.md) · [圆盘测试](https://github.com/KhronosGroup/glTF-Sample-Assets/blob/main/Models/AnisotropyDiscTest/README.md) | 绑定表记录通道分量、角度单位、强度和切线来源。用恒定方向、径向和分区强度夹具验证。 |

## 2  本地验证：哪些开关真的影响图像

使用本机 Designer 的 sbscooker 和 sbsrender，临时生成合成材质。直接连接原生节点，绕开尚未支持高级通道的在线桥接映射。没有打开用户工程。测试证明本机离线节点对特定输入有响应，不证明在线插件已接通，也不能证明外观物理正确。

**固定条件**：256² 球体，距离 2.5，FOV 30°，曝光 0，位移 0，仓库 studio 中性光，Base Color 输入三元组 (0.52, 0.42, 0.31)，粗糙度 0.32，默认金属度 0。比较中心 160² 的 8 位 RGB。MAE 是逐通道绝对差的均值；变化比例为任一通道相差大于 2 的像素占比。中心区域不覆盖全部轮廓。样本值用于排查功能，不是通用阈值。

| 对照条件 | MAE（0–255） | 变化比例 | 如何解释 |
|---|---:|---:|---|
| 基准重复 | 0.000 | 0% | 该设置下重复结果一致 |
| 金属度 0 → 1 | 24.125 | 95.9% | 正对照，改变反射模型 |
| 金属上各向异性 0 → 0.9 | 18.482 | 91.5% | 高光展宽且方向明确 |
| 各向异性角度输入 0 → 0.25 | 19.851 | 91.0% | 高光主方向改变，尚不能推导其他引擎的角度单位 |
| 无 AO → 接常量 0.2，强度默认 0 | 0.000 | 0% | 连接成功也可能没有贡献 |
| 同一 AO，强度 0 → 1 | 39.611 | 95.9% | 强度必须可读，避免悄悄把它设为 1 |
| 无 Specular → 接 0.95，仍用恒定 F0 | 0.000 | 0% | 来源选择器决定输入是否参与 |
| 同一贴图，切换为贴图驱动 F0 | 7.392 | 95.5% | 需要报告 F0 来源 |
| 清漆关闭 → 开启 | 9.771 | 95.9% | 仅验证简化清漆开关 |
| 无 Translucency，只开 SSS | 0.000 | 0% | 缺少有效遮罩 |
| Translucency 0.8，SSS 关 → 开，正面光 | 0.547 | 1.5% | 单看正面容易漏掉差异 |
| 同一对照，轮廓光 | 2.085 | 40.7% | 更易观察差异，也更受噪声影响 |
| 同一法线 (0.5, 0.8, 0.9)，DX → GL | 22.862 | 95.0% | 高光上下移动，不能据此推断哪种约定正确 |

![第一行各向异性，第二行 AO，第三行镜面与清漆](response.png)

第三行前两格比较 F0 来源，右格是基准材质开启简化清漆，应与第二行左格比。金属与非金属使用相同色值只为隔离变量。

![正面与轮廓光下的 SSS 开关](sss.png)

散射距离 0.6，RGB 距离比例 (0.8, 0.35, 0.15)。各对维持几何、材质和灯光一致。将有符号差值按 8×8 分块取均值再算绝对均值，正面和轮廓光分别约 0.098 和 0.248 码值。大量差异在块内抵消，不能把 40.7% 解读为散射覆盖率。应补有明显厚薄变化的几何、带遮挡的光影边界和多采样对照。

![同一法线的两种绿色通道约定](normals.png)

**第二项发现：一个 PBR Render 节点可以提供六个输出。** 单独离线实验一次接出全部端口，六张 256² PNG 均成功。图为各向异性金属球，展示 RGB，单独忽略非显示用途的 Alpha。球体在光照分量里近黑，同时镜面分量仍有明显响应，这种结果不能一概报成黑屏。

![同一次计算的六个原生输出](passes.png)

| 引脚 | 诊断问题 | 注意 |
|---|---|---|
| output | 合成外观 | 带显示处理的结果不可当作原始 Base Color |
| raw_irradiance | 入射照明和漫反射相关问题 | 不等同所有引擎的 Diffuse pass，Alpha 为不透明度 |
| raw_specular | 高光形状、反射方向 | Alpha 带镜面阴影信息 |
| normalws / normal | 世界空间和切线空间响应 | 这两个是渲染后的法线，不能替代源贴图。Alpha 含高度信息 |
| uv | 拉伸、接缝、方向、采样位置 | Alpha 为不透明度。UV 的 0/1 跳变本身可能正确 |

端口语义以 [Adobe PBR Render](https://experienceleague.adobe.com/en/docs/substance-3d-designer/using/substance-graphs/nodes-reference-for-substance-graphs/node-library/material-filters/pbr-utilities/pbr-render) 为准。正式实现应保留原始 Alpha 供诊断，预览时按语义选择是否合成。不要把两个 raw 输出直接相加当作 Beauty。

## 3  建议的检查流程

### 先确定检查对象

1. 识别平铺材质、独立 UV 资产、贴花或透明卡片。独立 UV 图不默认做无缝失败判定，不能把球体上的拉伸认作原网格错误。
2. 固定图版本、输入参数、种子、分辨率、纹理实际尺寸和重复次数。记录网格、UV、切线、朝向、相机、灯光、曝光、渲染器、采样、色彩空间与显示变换。缺失信息明确写 unknown。
3. 分开记录作者意图、源贴图、导出打包结果、渲染器实际使用的值。对每个语义输出记录来源节点、引脚、分量、变换、数值分布、是否绑定、需要的开关和未生效原因。
4. 有效性用数据判断。浮点图保留 HDR、负值和非有限值计数；常量 0 和常量 1 都可能合理。优先使用明确的 Usage 与导出模板，名称只作低置信度候选。不要默认所有图都是 ORM 或自动猜测法线方向。

### 主页和附页

| 页 | 布局建议 | 何时使用 |
|---|---|---|
| 快查 | 2×2：正面、白色掠射、球体、无光照底色 | 迭代中快速定位大问题。缺底色时优先显示主要有效通道 |
| 标准 | 3×3：正面、掠射、近景 / 平铺或原 UV、球、几何对照 / 底色、法线、粗糙度 | 保留旧接口和九宫格。Cube 标明软件近似。高级材质优先用原生柱体或镜面分量替换 Cube |
| 分量诊断 | 3×2：上文六个原生输出 | 颜色不对、反射不对、模型方向存疑时打开。相同机位共享计算 |
| 通道证据 | 2×2 至 3×3：按实际通道选择，附直方图、覆盖率和问题定位 | 原始数值与显示图分开。颜色与金属联合判定，不能用一个全图均值代替 |
| 专项 | 每项 2–6 格，同组机位严格锁定 | 只增加命中的项目。用户可要求全部导出或单独取原尺寸 |
| 引擎复核 | 2×2：标准棚光、目标环境、实际资产近景、远景或运动样本 | 需要对应网格、着色器和运行时。没有证据则标为未测 |

建议保留每页最多 9 格，增加页数而非把所有项目缩进一张图。默认先发首页和剩余页清单。若检测到不支持的关键层，应在首页顶部明示。给定明确的 views 时保持原顺序，不得静默替换。任何近似渲染都应标明后端。

### 校准规则

- 固定灰阶色卡、介质灰球、铬球和粗糙度阶梯。铬球检查灯源覆盖和反射方向，灰球检查明暗过渡，阶梯检查响应顺序。光源、相机或色彩链版本变化时重新跑一次，无需每次重复。
- 18% 线性灰按标准 sRGB 编码约为 118/255。它是输入参考，在受光、高光、曝光和显示变换后不要求图像仍等于 118。上轮 117 灰卡只是本机回归锚点。0.04 线性约为 56/255，0.04 编码值约 10/255，都不能与介质反射 F0 直接混用。[sRGB 转换](https://www.w3.org/TR/css-color-4/#color-conversion-code) · [Khronos PBR Neutral](https://www.khronos.org/news/press/khronos-pbr-neutral-tone-mapper-released-for-true-to-life-color-rendering-of-3d-products)
- 固定中性环境与固定曝光做审查。独立测试环境旋转、强方向光、柔光，以及自定义 HDRI。背景颜色、HDRI 可见度与照明分别记录。灰色灯光不等于已实现 Khronos PBR Neutral 色调映射。
- 正式跨软件比较必须携带颜色管理和编码信息。Base Color、发光可能需要颜色转换；法线、金属度、粗糙度、AO 和遮罩通常作为数据。缩略图可视化不能替代原始浮点检查。不要用全局白平衡或逐帧自动归一化消除问题。

## 4  专项检查与触发

把材质视为多个特征的组合。以下为建议流程，尚未接入 MCP。判断时排除已知无效 UV 区域，保留小面积异常的定位，不能仅用像素占比忽略金属饰钉等小区域。

| 特征 | 触发与对照 | 必须避免的误判 |
|---|---|---|
| 金属与混合表面 | 统计金属遮罩近 0、中间、近 1 区域；联看各区底色及粗糙度。球、柱、条形反射源，固定相机旋转环境 0°、90°、180°，输出镜面分量 | 全黑 Metallic 不触发金属专页，全白常量应触发。过渡、滤波、混材可出现中间值。金属缺少亮反射环境时可能很暗 |
| 各向异性 | 比较强度关/开、角度输入 0/0.25、恒定方向/径向图案以及镜像 UV。先锁灯改切线，再锁切线转灯。记录目标编码 | 方向常量 0 可有效；强度为 0 时有方向图也不保证生效。SD 两张标量与 glTF 的 RG 方向、B 强度需显式转换，不能复制通道名 |
| SSS | 有效遮罩和散射控制共同判断。正光与侧逆光各做开关对照，再检查长度尺度与分色。最终用厚薄阶梯或耳廓状薄边样件 | 不把 SSS、透射和透明覆盖混用。SD 原语不能证明真实厚度响应；引擎的屏幕空间结果需距离和屏幕边缘测试 |
| 清漆及多层 | 先锁底层做涂层开关 A/B，再改变底层粗糙度或法线继承。观察两层高光能否分辨 | 当前 SD 节点只有简化清漆。不能用标量替代用户的逐像素 Coat Normal、Color 和 Roughness 后宣称已验证 |
| 透明裁切 | 用黑、白和棋盘背景，检查阈值、边缘污染、色边、Mip 覆盖率及阴影 | Alpha 不等于透射。需要在运行时检查双面、排序、阴影和预乘 |
| 透射、折射、吸收 | 背景网格、薄片与有厚度的封闭几何，对比不同厚度与 IOR，检查透过色和畸变 | 只有不透明度输入就标为缺少透射后端。[Khronos Transmission](https://github.com/KhronosGroup/glTF/blob/main/extensions/2.0/Khronos/KHR_materials_transmission/README.md) · [Volume](https://github.com/KhronosGroup/glTF/blob/main/extensions/2.0/Khronos/KHR_materials_volume/schema/material.KHR_materials_volume.schema.json) |
| 发光 | 关闭泛光做发光开关 A/B，记录线性峰值和曝光包围。再单独查看泛光与周边受光 | PNG 高光饱和不代表源数据越界。光晕不证明参与 GI |
| 高度与法线 | 相同灯位下对比仅法线、仅高度、二者同时；侧面看轮廓，检查单位和中性高度；用带箭头的斜坡核验绿通道约定 | 高度已烘进法线时要防重复。正常向量长度不能证明 Y 方向正确。位移 0.001 是安全预览起点，不能当通用物理尺度 |
| 织物、绒毛、虹彩 | 掠射、逆光及多个观察角度，检查边缘增亮与角度变色 | 原生节点无对应层时仅查看源通道，另交支持该模型的后端验证 |
| 远景稳定性 | 对实际比例和 Mip 层做远近与小角度连续采样，检查细高光跳动、花纹摩尔纹、透明边缘 | 3×3 平铺只能提示重复，不能代替抗锯齿、压缩和运动检查 |

## 5  仓库改造顺序

### P0 先让报告可信

1. 在 [material.py](../../../packages/sd-mcp-plugin/sd_mcp_bridge/sd_mcp_bridge/handlers/material.py) 的 sources 前保留全量输出清单。当前白名单外的输出会丢失，不能据此判断材质没有该属性。支持独立的规范名、精确节点名和分量映射。特别处理 anisotropyLevel 与 anisotropyAngle 的大小写。
2. 每个通道单列状态：缺失、未连接、有效常量、已连接但被开关禁用、已绑定待验证、已观察到响应、仅近似、后端不支持。少量 A/B 差值只证明有变化。未测项不计为通过。
3. 在 [analyze.py](../../../packages/sd-mcp-server/src/sd_mcp_server/vision/analyze.py) 保留现有全精度分析，按语义分派。当前 pbr_range 只按灰度或彩色给通用提示，可能把合法常量当成问题。修正亮度提示中的线性和 sRGB 单位，增加分区抽样、金属与底色联合警告。未声明色彩空间的图只给描述性统计。
4. 在 [vision.py](../../../packages/sd-mcp-server/src/sd_mcp_server/tools/vision.py) 保留旧版显式视图和顺序。屏蔽纯背景对亮度和剪切统计的影响；光照分量、遮罩、镜面图各用独立规则。保留使用的灯光、实际曝光、材质版本和暂未检查的项目。让检查方案在渲染之前就可查看。

### P1 原生诊断与自动组页

先接六路输出和预览缓存，再依次接 Specular、AO 权重、各向异性、SSS、清漆标量。禁用时说明原因，不自动补造作者缺失的数值。手动覆盖仅作用于临时副本。AO 建议先做开关对照，防止既有底色已含遮蔽又叠一遍。

建议接口草案，以下字段尚未发布：

~~~python
plan = sd_plan_material_review(graph_id=gid, profile="auto", target="generic")
sd_review_material(graph_id=gid, lighting="studio", page="overview")
sd_review_material(graph_id=gid, lighting="studio", page="diagnostics")
sd_review_material(graph_id=gid, lighting="studio", page="anisotropy")
~~~

把计划与结果分开。计划保存图版本、有效通道、建议页、预计原生计算次数、跳过项及原因。相同图版本、参数、机位、分辨率和灯光共享一次计算；不同视角独立渲染。切换实例、图版本或依赖发生变化时丢弃旧结果。失败清理临时包，不改源图、不动视口、不自动调用桌面。

### P2 目标后端与回归

第一批夹具建议选灰卡、灰球、铬球、粗糙度阶梯、全黑/白金属图、局部金属边、各向异性圆盘、法线斜坡、SSS 厚薄件、双层漆、透明卡和 HDR 发光。每个夹具包含正例与故意失效的反例。使用固定种子，记录重复基线、受影响区域、平均和高分位差异。对高光还应比较峰值位置、主轴和宽度；对 SSS 比较跨阴影边界的扩散宽度。先建立同后端噪声分布，再定适用的回归容差。

第二条验证路径可从 Blender 后台测试场景开始，提供标准网格、固定灯光与渲染层；优先服务实际交付平台时，直接在 UE 或 Godot 准备同一批几何和导入预设。跨平台记录参数转换、无法映射的层、实际单位和版本。全部为后续方案，本次未创建引擎项目。

**验收红线**：同一输入不可在界面中显示为已启用而实际被忽略。缺失后端不能用软件 Cube 代替。未核对颜色空间、尺度或目标平台时，结论须明确限定在本次测试环境。

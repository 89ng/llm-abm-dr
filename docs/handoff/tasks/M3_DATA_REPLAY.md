# M3 数据适配 定时回放与随机策略接口

使热物理、LLM和集成模块可以在没有完整实时居民模型时分别开发。负责将归档数据转成公共接口，并为M4提供经过核验的问卷字段和策略测试输入。

## 所有权

负责 `src/urban_energy/behavior/adapters/`、`replay/`、`tests/replay/`、`tests/data/`、虚构fixture和本地派生fixture构建工具。不改物理方程、LLM请求池或同事尚未交付的随机算法。

## 输入和身份

按file_manifest找到本地源文件。所有派生数据绑定源SHA256和转换版本。仅对旧归档生成一次性entity_crosswalk，并用第10行以后的记录验证survey/agent与household编号关系，不能使用id减一。后续同事新输出采用团队统一ID，直接读取该ID并检查唯一/引用一致性；不让历史映射成为永久主线或其他模块的开发阻塞。

保留原始文件；原始数据、私有crosswalk和含传记的中间文件放data/local，不提交Git。对外导出仅包含必要数值、替代ID和审阅后的活动代码。thoughts/profile不属于热模块fixture。

区分四个不同归档轨迹：rand48、result16h、result24h、result48h。按day乘86400加t恢复时间，声明最后600秒hold。严格处理快照/区间解释和900秒到公共网格的能量守恒重采样。

## 清洗规则

检查missing household358、household669缺负荷、缺热参数、零面积、住房类型哨兵值、非住宅匹配、复合热源。输出数据质量报告、有效样本mask和每项插补来源。

total_kw并非电器列之和，使用明确的权威通道标记；取得同事解释前不默默改写。occupancy/sleeping先作为家庭布尔值保存；若测试使用全户人数近似，显式标记。

自由文本映射用确定性字典/规则，保留unknown比例和人工审查入口。多层JSON解析限制大小和深度，禁止eval。累计energy字段只用于历史诊断。

## 回放器

实现fast virtual、paced、fault三种模式，使用有界队列、watermark和frame_end。模拟时间推进由数据齐备和coordinator提交决定，墙钟延迟只影响等待。

支持替代transport的清晰边界：首版Python asyncio.Queue或异步迭代器即可；未来跨进程可保持同一JSONL契约。不要为第一版添加Kafka/MQTT/Redis运维依赖。

## 三类独立运行

1. `archived_trace`：提供固定活动/负荷，不改变轨迹；反馈仅记录。
2. `scripted_feedback`：确定性舒适/DR脚本，用于证明完整闭环与权限。
3. 组合运行：archived_trace提供活动，M4交付的survey_feedback_v0产生实时控制；M3提供接线示例，不另写一份反馈策略。

回放及scripted测试策略实现公共接口。M4的问卷策略使用同一接口。保留适配未来生成器的入口和字段对照模板，不假设其语言、内部状态或GPU能力。

## 交给同事的对接问题

- person/household ID如何对应，occupancy是人数、概率还是布尔值？
- 时间是区间开始、结束还是采样点，功率是平均值还是瞬时值？
- total_kw如何组成，共用洗衣设备和底荷如何分摊，是否含HVAC？
- 可否按步输入室温、舒适和动作结果并改变后续行为？
- RNG如何设种子、恢复与分批，是否能输出状态快照？
- 设定点、容忍温差、意愿预测字段分别来自什么原题/模型？

未得到答案的字段保留质量标记和adapter限制，不擅自写成已验证事实。

## 独立验收

10人48小时快速回放跨日单调、每人288个snapshot，声明后覆盖172800秒。更改投递顺序/延迟/倍速不改物理输入或动作提交顺序。600和900秒重采样到300秒保持积分能量和占用时长。

fixture必须覆盖多人同户、无权限中央控制、持续不适撤回DR、长活动中途事件、容量不足、重复/缺失/乱序和重启。坏数据独立成组，预期拒绝或插补必须可断言。

交付合法synthetic fixture、派生fixture构建命令和manifest、原数据审计、future stochastic adapter协议、无需付费API的replay demonstration。不要把已有10人轨迹标成500人验证。

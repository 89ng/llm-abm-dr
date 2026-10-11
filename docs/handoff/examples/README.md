# 虚构接口示例

这些文件是完全虚构的消息和参数，用于M0建立类型与校验、M2/M3/M4独立开发。没有原始问卷、传记、地址或真实家庭身份。

读取顺序为scenario、behavior_frame、observation、decision_batch、step_result、feedback。transport.jsonl展示行为frame及完成watermark。例子是单个300秒区间，不是完整可运行模拟器；各工作包把它扩为可执行fixture。

step_result的数值由固定供热3500W、内部及太阳得热300W、室外0°C、C=10000000J/K、UA=100W/K、初温18.4°C的解析1R1C计算。内部及太阳得热可分为人员90W、电器200W乘0.9和太阳30W。热泵COP3.5仅用于此虚构单元测试。目标20.5°C仍不可达，温度由能量平衡变化。

问卷策略测试应另设置明确先验、固定随机流和事件，使用同样观测与决定契约，不把本例的scripted决定当作所有策略必须输出的答案。

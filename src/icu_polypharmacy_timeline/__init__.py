"""ICU 多药联合时序工作台。

子系统：临床系统（CIS）/ 重症医学（ICU 医嘱执行与药学）。
方法族：多源时序对齐（HL7 v2 over MLLP 入站 + HIS 视图 UNION 汇聚
+ LEAD/LAG 窗口配对 + FHIR R4 MedicationAdministration 出站确认）。

本包仅承载产品代码；运行入口位于 ``icu_polypharmacy_timeline.run`` 子模块，
不由 orchestrator 在收到导入时自动启动。
"""

__version__ = "1.0.0"

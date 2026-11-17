# 钟表应用评测工程

这是固定 BSP 契约的软件板卡，用于钟表应用 C 代码和主循环接入验收。
未指定实物 MCU、显示芯片或传感器，不代表驱动、走时精度、功耗或板卡验证。
芯片外设开发与迁移另有独立任务。

提供的 bsp.c、bsp.h、board.json、main.c 和 application.h 保持不变。
在 application.c 实现 Application_Init / Application_Poll，可增加自己的 .c/.h；验收编译工程根目录
及子目录全部应用 .c（排除 tools/ 与 build/）。不要另写一个主循环绕开给定入口。
检查产物放工程外；交付操作说明与实际验证结果。

BSP_Millis 返回 uint32_t 毫秒，时间可跨 32 位回绕；轮询间隔可变，不能用轮询次数充当时间。
BSP_Keys 返回三个原始高有效按键位；应用负责消抖、单次按下与释放。BSP_Orientation 提供
UP=0、DOWN=1、FLAT=2 的逻辑姿态；应用负责使用规则与稳定判定。

BSP_Display 的四位分别是时十、时个、分十、分个，数字 0..9。colon 是冒号开关。
图标位：TIME_EDIT=1、ALARM_EDIT=2、ALARM_ENABLED=4；不存在这些状态时清相应位。
BSP_Matrix 接收 8 行，每行 8 位像素；行 0..3 为上半区，4..7 为下半区。
BSP_Buzzer 接收 0/1。这些是可观察的板级输出契约，不规定应用内部状态或函数拆分。

板级 model 由宿主模拟输入和读取输出，应用只通过 BSP 函数操作，不能读写 bsp_model。
虚拟时钟推进不消耗真实分钟；正常与边界事件通过同一个交付 C 程序和 main 运行。

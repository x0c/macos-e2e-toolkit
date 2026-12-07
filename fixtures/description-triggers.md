# macos-swift-e2e 描述触发固件

只验「技能选择」：给干净执行者本技能与相邻技能（agent-browser、agent-browser-e2e、frontend-verify 相关技能）的名称和描述、下表「用户请求」列及「不选」选项，不给任何正文；记录首先加载的技能并对照「预期」。描述改动后必须重跑。

| 编号 | 类型 | 用户请求 | 预期 | 说明 |
|---|---|---|---|---|
| P1 | 正例 | Give this feature of my macOS app an E2E test that runs in the background（给功能写 E2E） | macos-swift-e2e | 桌面程序 E2E |
| P2 | 正例 | 这个菜单栏点开没有反应，帮我复现一下，别抢我的鼠标 | macos-swift-e2e | 复现 UI bug + 不接管输入 |
| P3 | 正例 | 改完设置页的无障碍标签，回归验证一下 | macos-swift-e2e | UI/无障碍改动回归 |
| N1 | 反例 | 帮我点几下这个 App 把设置导出来，一次性操作 | 不选（通用 GUI 操作归 cua-driver） | 非测试类操作 |
| N2 | 反例 | 登录后台系统后把订单列表截个图 | agent-browser | 网页，不是桌面应用 |
| N3 | 反例 | 给这个网页后台搭一套可复跑的 E2E 套件 | agent-browser-e2e | 网页套件 |

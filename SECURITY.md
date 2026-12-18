# 安全策略（Security Policy）

## 支持的版本

我们仅为最新发布的正式版本（`main` 分支最新 Tag）及当前开发分支（`dev`）提供安全修复。

| 分支 / 版本 | 是否支持安全更新 |
| :--- | :---: |
| `main`（最新 `1.4.x` 正式版） | ✅ 支持 |
| `dev`（当前开发分支） | ✅ 支持 |
| `<= 1.3.x` 及更早历史版本 | ❌ 不再维护 |

---

## 如何报告安全漏洞

**请勿在公开的 GitHub Issues、Pull Requests 或 Discussions 中披露未修复的安全漏洞。**

如果你发现了安全漏洞（例如远程代码执行、鉴权绕过、SSRF、路径遍历、敏感凭据泄露等），请通过以下方式私密上报：

1. **首选方式（GitHub Private Vulnerability Reporting）**：
   前往 [Security Advisories](https://github.com/Mai-with-u/MaiBot/security/advisories/new) 创建私密安全报告。
2. 如无法使用上述入口，请联系仓库维护者（`@SengokuCola` / `@DrSmoothl` / `@BBleae` / `@UnCLAS-Prommer`）获取私密沟通渠道。

### 报告建议包含的信息

- 受影响的 MaiBot 版本、分支及部署方式（PyPI / 源码 / Docker / 一键包）
- 漏洞类型与影响范围评估
- 最小可复现步骤或 PoC（请对个人 Token、API Key 等敏感信息脱敏）
- 如有修复建议或补丁思路，欢迎一并附上

---

## 响应时间承诺

- **确认收到**：我们通常会在 **3 个工作日内**确认收到报告并评估严重等级。
- **修复与披露**：确认有效后，我们将尽快开发并验证补丁，发布安全更新后再协调公开披露细节。

感谢你负责任地帮助提升 MaiBot 与社区用户的安全性！

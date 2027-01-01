# Relay Hub

一站式 AI 中转站账号管理面板：聚合多个 NewAPI / Sub2API / one-api 中转站的余额、签到、Key 管理与调用，并把它们合并成一个统一的 OpenAI 兼容端点。

> 起源于个人自用工具，逐步迭代出健康度调度、人机验证自动化、统计图表等能力，现开源分享。

## 功能特性

### 🗂 站点管理
- **多站点聚合看板**：余额、已用、趋势 sparkline 一屏总览，支持多用户（管理员可见全员站点）
- **站点类型全覆盖**：
  - `oneapi` / New API 魔改系：登录、签到、Key 管理、模型价格
  - `sub2api` 系：登录（含 Turnstile）、Key 管理（分组选择）、聚合
  - `apikey` 直连：仅端点 + Key，查阅余额 / 模型 / 聚合，无需账号
- **签到自动化**：每日定时全站签到，失败自动重试（当天最多 4 轮）；「已签 / 频控」类响应（中英文）正确判定，不轰炸上游；结果明细面板可见；支持站点自定义签到路径（含魔改外挂的绝对路径语法 `!/path`）
- **验证码自动化**：内置 Camoufox（反指纹 Firefox）自动通过 Cloudflare Turnstile 复选框
- **PoW 工作量证明**：自动求解 NewAPI 魔改站的 SHA-256 PoW 登录挑战

### 🔗 聚合网关
- 把多个中转站合并为一个 OpenAI 兼容端点（`/v1/chat/completions` + `/v1/models`）
- **健康度感知调度**：健康 > 近期失败降级 > 熔断冷却；同层保持配置顺序
- **指数冷却熔断**：连挂 2 次进入冷却，5 → 10 → 30 分钟指数升级，恢复自动复位
- **流式透传**：SSE 完整转发，立即返回响应头规避反代 524，等待期 10s 心跳
- **故障转移**：连接异常 / 5xx / 上游临时错误自动切下一个上游

### 📊 统计图表
- 调用记录持久化（JSONL，最近 1000 条）
- 近 7 天调用趋势（成功 / 失败堆叠柱状图）、近 24 小时分布
- 各上游可用率（成功率、EWMA 延迟、成功失败计数）
- 全部自绘 SVG 渲染，**零外部依赖**

### 🧠 聚合模型广场
- 一屏汇总所有上游可用模型，同名模型合并展示「N 家」徽标与各家价格对比
- 一键实测：任意模型发一次最小请求走完整调度链路，返回延迟与命中上游
- 搜索过滤，价格带 TTL 缓存 + 并行拉取，打开即秒级渲染

### 🪪 内测注册申请
- 登录页开放「申请内测资格」表单（账号 / QQ 号 / 备注），管理员审核后开户
- QQ 号一键复制方便进群核对；同账号 / 同 QQ 重复申请拦截；同 IP 限频防灌水
- 待审数量角标实时显示在「👥 账号」按钮上

### 🛡 可靠性与风控友好
- **登录态持久化**：cookie 会话落盘，进程重启免重登（对账密站零请求）；sub2api 站 token 天然落盘
- **重启错峰**：后台刷新随机延迟打散，避免同 IP 并发登录的脚本特征
- **配置原子写**：写锁 + 临时文件 rename，写前自动备份（保留 10 份），杜绝配置写坏
- **首页秒开**：过期站点余额后台异步刷新，失败站 60s 节流重试，不再拖慢加载

### 🛠 其他
- 多用户账号体系（管理员 / 普通用户），站点归属隔离
- Key 快捷导出（Cherry Studio 等客户端格式）
- Token 获取辅助：注入式取 Token 面板、快捷指令脚本
- 命令行模式：`list` / `checkin` / `tokens` / `export` 全功能 CLI

## 快速开始

```bash
# 依赖: Python 3.9+ (Turnstile 自动过盾需要额外安装 camoufox, 见下文)
pip3 install flask requests

# 生成配置模板
python3 relay_hub.py init
# 编辑 sites.json, 填入你的站点信息

# 命令行看板 / 签到
python3 relay_hub.py list
python3 relay_hub.py checkin

# 启动 Web 面板
python3 relay_hub.py serve --host 0.0.0.0 --port 8080
```

浏览器打开 `http://<host>:8080`，用配置里的管理员账号登录。

### 开启 Turnstile 自动过盾（可选）

部分站点登录带 Cloudflare Turnstile 人机验证，面板会用 [Camoufox](https://github.com/daijro/camoufox)（C++ 层反指纹的 Firefox）自动通过：

```bash
pip3 install camoufox
python3 -m camoufox fetch    # 下载浏览器内核 (~200MB)
```

### 公网访问（可选）

推荐用 Cloudflare 命名隧道把面板暴露到公网（免公网 IP）：

```bash
cloudflared tunnel --protocol http2 run --token <你的隧道Token>
```

> 提示：沙箱 / 容器内 UDP (QUIC) 网络易抖动掉线，加 `--protocol http2` 强制走 TCP 更稳。

## 配置说明

`python3 relay_hub.py init` 生成的 `sites.json`：

```jsonc
{
  "users": [
    {"name": "admin", "password": "请修改我", "role": "admin"}
  ],
  "sites": [
    {
      "name": "示例站",
      "base_url": "https://api.example.com",
      "owner": "",                     // 留空=所有人可见; 填账号名=仅该账号(及admin)可见
      "username": "",                  // oneapi / sub2api 填账号, apikey 直连留空
      "password": "",
      "access_token": "",              // 填了则免密直连 (登录成功后也会自动写回)
      "api_key": "",                   // apikey 直连类型的 sk- Key
      "check_in": true,
      "check_in_paths": [],            // 自定义签到路径, "!/checkin/api/claim" = 域名根下绝对路径
      "type": "oneapi"                 // oneapi | sub2api | apikey
    }
  ],
  "public_url": ""                     // 可选, 面板顶部「前往正式站」链接
}
```

聚合网关在面板「🔗 聚合 API」弹窗里配置：启用开关、上游列表（站点 / Key / 启用），保存后即可用聚合 Key 调用 `/v1/chat/completions`。

## 架构

单文件 Flask 应用（`relay_hub.py`），无数据库：

| 存储 | 路径 | 说明 |
|---|---|---|
| 站点 / 用户 / 网关配置 | `sites.json` | 唯一事实来源, 热加载 |
| 余额历史 | `.cache/balance_history.json` | sparkline 数据 |
| 聚合用量 | `.cache/gateway_usage.json` | 按用户/日期/上游累计 |
| 调用记录 | `.cache/gateway_calls.jsonl` | 最近 1000 条, 统计图数据源 |
| 会话密钥 | `secret.key` | 首次启动自动生成 |

## 安全提示

- 面板口令务必修改强密码；公网部署建议置于反代 / 隧道之后并开启 HTTPS
- `sites.json` 含站点凭据，**切勿提交到公开仓库**（本项目开源的仅是代码）
- 聚合 Key 拥有所有上游的调用权限，泄露请立即在面板「重新生成」

## License

[MIT](LICENSE)

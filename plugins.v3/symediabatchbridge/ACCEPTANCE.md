# V3 2.0.0 兼容验证

日期：2026-11-06。V2 历史服务验收不作为 V3 的云端验收。

## 验证环境

- 官方镜像：`jxxghp/moviepilot-v3:3.2.4`
- 镜像摘要：`sha256:bf04fb766b9d3206dfcddbcc2643a88072533f7a270003656d980b84189d09d7`
- 宿主源码：`3b156a545f14fea0285cd3ed3ea4aa49d97faa57`
- 官方插件规范：`5153a8c624e3ebb0bf897848fff5c587e8fddcc4`
- Python 3.14.7；容器网络关闭；未挂载生产配置、媒体或密钥。

## 本次结果

| 范围 | 结果 |
| --- | --- |
| 115 V2 原有回归 | 686 通过，原源码及原测试保留 |
| 115 V3 专用离线回归 | 12 通过 |
| 两个 V3 插件市场、类、版本历史及依赖清单 | 3 通过 |
| 两个新副本及 ChatGPT 原副本的实际 V3 SDK 检查 | 26 通过 |
| 联邦组件交互 | 3 通过；生产构建成功 |
| 真实 115 上传、CD2/Symedia 移交及通知送达 | 未执行 |
| 生产 MP 切换与插件部署 | 未执行 |

实际宿主检查加载原生 SDK、基类、TransferHistory、U115Pan、RequestUtils、
事件分发器和动态 API 注册器。仅替换外部 I/O 或认证主体：

- 在 requests `HTTPAdapter.send` 计数，确认写请求断开或重定向不隐式发送第二次。
- 429 冷却落库后重新实例化 Store，后续请求仍被拦截。
- 实际启用、重载和停止插件，原生下载/整理适配器可构造，调度入口不重复。
- 页面 JSON 响应通过 FastAPI 实际校验；未登录和普通用户被拒绝，管理员可操作。
- 使用真实 V3 整理记录生成作品、年份、类型及季集通知。
- 含 HASH、普通上传分片、目录回执、游标、通知及活动的合成旧库迁移两次；
  worker 锁生效，原字段保持，迁移前备份内容一致。

## 复现

离线测试需要 Python、pytest、pydantic、requests、FastAPI、APScheduler（包名 apscheduler）。
原生宿主测试还需要实际 V3 的完整依赖，不能用离线 SDK 替身代替。

```sh
python -m pytest tests/v3/symediabatchbridge tests/v3/test_release_contract.py -q
python -m unittest discover -s tests/v3/doubanrankplusoptimized -p '*_regression.py' -v
# 以下只在无网络、无生产挂载的官方 V3 测试环境执行
MP_V3_TEST_HOST=1 python -m pytest --rootdir=tests/v3 --confcutdir=tests/v3 tests/v3/test_native_plugins.py tests/v3/chatgptplusultra -q
```

源代码合同测试可通过 `MP_V3_CONTRACT_SOURCE` 指向固定版本的 MP 源码根目录。
没有提供源码时只跳过对应源码检查；实际 V3 测试不能省略。

前端在 `frontend` 中执行 `npm ci --ignore-scripts`、`npm test`、`npm run build`。

V2 的真实服务历史记录保存在仓库 `plugins.v2/symediabatchbridge/ACCEPTANCE.md`。

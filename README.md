# 数据校验规则引擎

接收各数据源提交的校验任务，按规则集分配可过期的校验租约，核对校验报告与异常记录。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 统计对账回执

校验报告、异常明细和质量复算共用同一份输入口径（`app/services/counting.py`）：

* **行数按实际校验行数计**：`校验行数 = 通过行数 + 失败行数`，通过率/异常率的分母永远是校验行数。
* **原因按规则条数计**：一行同时违反 R4、R7 只算 **一个失败行**，但记 **两条规则原因**（`R4@2`、`R7@2`）。

管道生成报告时同时签发一份**历史回执**（`reconciliation` 模块），固定这一轮的分母、失败行、规则失败条数和原因清单。迟到补写只会改变“写入状态”；复算只读回执基线和当前异常明细，另一次实际复验产生的新失败不会进入旧报告。

```sh
# 报告当前对账详情（哪项被勘误、哪项仍有效）与全部回执
curl http://127.0.0.1:8000/api/quality/reports/4/reconciliation
curl http://127.0.0.1:8000/api/quality/reports/4/receipts

# 质量复算：request_id 持久受理，resume=true 继续办结
curl -X POST http://127.0.0.1:8000/api/quality/reports/4/recompute \
  -H 'Content-Type: application/json' -d '{"request_id":"REQ-1"}'
curl -X POST http://127.0.0.1:8000/api/quality/recompute-requests/REQ-1/resume

# 原因勘误：只调整违规原因清单和失效依据，不改变校验行数
curl -X POST http://127.0.0.1:8000/api/quality/reports/4/corrections \
  -H 'Content-Type: application/json' -d '{"reasons":["R7"],"basis":"重复采集"}'

# 对账后签收；同一 request_id / 同一回执只落一笔有效质量签收
curl -X POST http://127.0.0.1:8000/api/quality/reports/4/recheck
curl -X POST http://127.0.0.1:8000/api/quality/reports/4/signoff \
  -H 'Content-Type: application/json' -d '{"receipt_id":1,"request_id":"SIGN-1"}'
```

签收入口会拒绝“未齐”回执（原因没有全部写入时不能确认统计）；若存在持久受理的复算，会先恢复办结再交回同一签收请求；上次只收到未齐提示时，也允许签收入口自己执行最后一次复算。

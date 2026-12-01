# 石膏试浇排气预检（FastAPI）

石膏试浇前，用 `/docs` 录入等厚模腔格图与排气槽登记。服务按行推进模拟液面，
计算**所有行通用的最短整秒时长**、指出**限速行**；若某行无法排气，则保留登记并
给出**最早须停的行与腔格**。

## 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs
```

不需要 Docker 时：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

## 在 /docs 里怎么录

1. `POST /precheck`：提交 `mask`（最多 32 行 × 32 列）和 `slots`（最多 16 条）。
2. `mask` 按图纸行序写，第 0 行是最上面一行；`#`/`X`/`1` 为腔格，
   `.`/`0`/`_`/空格为实体。浇注从最下面一行开始向上推进。
3. 每条槽：`slot_id`、`cells`（槽口所在腔格，`[行, 列]` 列表）、
   `displacement`（每秒能排的整数格数）。`displacement: 0` 或
   `"blocked": true` 表示堵槽——排量按 0 计，**登记保留**。
4. 同一 `slot_id` 登记在多个腔格，就表示多片共用这一条槽。
   同一腔格不能同时登记给两条槽。

`POST /registrations` 会登记并预检（无法排气也照样登记）；
随后 `PATCH /registrations/{id}/slots/{slot_id}` 改排量或堵槽，服务端保留登记并立即重算。
内存存储，进程重启即清空（见「待补」）。

PATCH 的并发与一致性约定：

* **只改传入的字段**：未传的字段保持现值。同一登记（哪怕同一槽）的并发保存
  按登记逐把锁串行合并，后到的请求在最新生效值上叠加自己的字段，
  不会把别人刚改的字段冲回原值。
* **一起生效**：新槽值与两种口径（`pooled` / `per_pocket`）的预检结果作为一份
  「登记 + 结论」原子生效；成功回包就是本次保存对应的那份，`revision` 逐次递增。
* **复算期间可读**：重算进行中，`GET /registrations/{id}` 仍返回上次生效的槽值
  与结论（旧 `revision`），对别的登记的读写在各自的锁下照常进行。
* **报错只退当笔**：复算抛错时不落库，仅当次请求收到 422，登记保持原状。
* **无法排气仍保存**：算出 `feasible=false` 不是错误——登记照常保存，
  响应给出最早须停的行（`blocked_row` / `blocked_pour_step`）与受阻腔格
  （`blocked_row_cells` / `blocked_cells`）。

## 计算口径

* **分片**：每次推进前，把尚未淹没的腔格按四邻连通分成若干「片」。
* **本行体积**：每片只需排出本行即将淹没的那部分，即该片落在当前行上的腔格数。
* **可用槽**：槽口必须落在本片仍露的腔格里。已淹没的行（行号大于当前行）里的
  槽口不再算数；尚未淹没的行（行号小于当前行）里的槽口仍算，因为整片未淹腔格
  彼此连通，空气可以从本行经本片升到那里排出。
* **共用槽**：多片共用同一条槽时，该槽的排量是**一份共享预算**，不是每片各拿一份。
  每行最短整秒用最大流判定（`pooled`，默认）。
  `per_pocket` 是每片独享排量的对照口径，响应里的 `comparison` 同时给出两者，
  `shared_slots_binding` / `binding_rows` 指出共用槽是否把某行拖慢。
* **整秒**：每行时长取 `ceil(体积 / 可用排量)`，共用时按最大流可行性二分；
  所有行取同一整秒时长，等于各行时长的最大值。`limiting_rows` 即取到该最大值的行。
* **无法排气**：某片本行有体积、却没有排量大于 0 的可用槽。
  此时 `feasible=false`，`blocked_row` / `blocked_pour_step` 为按浇注次序**最早**
  遇到的行，`blocked_row_cells` 是该行必须停止淹没的腔格，`blocked_cells` 是受阻
  空腔内全部仍露的腔格。上方各行不再计算。

## 实测样例

共用槽限速（两个 1 格宽的孔共用 1 格/秒的槽）：

```
mask = ["#.#", "#.#", "#.#"]
slots = [{slot_id: "S", cells: [[0,0],[0,2]], displacement: 1}]
→ seconds_per_row = 2, limiting_rows = [2,1,0]
  comparison = {pooled: 2, per_pocket: 1, shared_slots_binding: true}
```

堵槽（单行 `##`，槽 S 登记在 `(0,0)`、1 格/秒；本行体积 2 格，故初始为 2 秒）：

```
POST /registrations → seconds_per_row = 2
PATCH /registrations/{id}/slots/S {"blocked": true}
→ feasible = false, blocked_row = 0, blocked_row_cells = [[0,0],[0,1]]
  登记仍在 GET /registrations 中列出
```

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

`tests/test_model.py` 含 40 组随机样例，用穷举分配交叉验证共用槽最大流的结果。

## 项目结构

```
app/model.py        格图解析、连通分片、最大流、逐行求秒
app/service.py      登记存储（线程安全内存）、双口径对比
app/schemas.py      请求/响应模型（/docs 的表单来源）
app/serializers.py  内部结果 → 响应
app/main.py         路由
tests/              pytest 用例
```

## 待补 / 已知限制

* 登记存在内存中，重启丢失；未接数据库或持久化文件。
* 单进程内存态，多副本部署时各副本互不可见。
* 排量按整格/秒建模，未考虑液体黏度、温度、浇注速率等连续因素。
* 只支持四邻连通与逐行推进，没有斜向连通或非矩形模腔。
* 无鉴权、无限流；面向车间内网预检用途。

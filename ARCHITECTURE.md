# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py`: một coordinator, năm agent chuyên trách và một
verifier, tất cả chạy tuần tự trong một tiến trình, lấy dữ liệu chỉ qua `ResilientGateway` (MCP).
Tài liệu mô tả quyết định kiểm chứng được qua code và trace, không ghi prompt hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
        │  (CLI ghi case_received)
        ▼
 Coordinator ── read_claim(customer_message) ──▶ ý chính: REFUND | CANCELED | UNAVAILABLE | DELIVERY | PAYMENT | UNKNOWN
        │
        ├─▶ order-agent ── get_order, get_order_items ─────────┐
        │        └─ found=false ─▶ insufficient_evidence        │
        │                                                       │
        ├─▶ (theo ý chính + order_status) một nhánh:            │
        │     refund-agent   ── get_refunds                     │
        │     payment-agent  ── get_payments                    ├──▶ ResilientGateway ──▶ MCP Evidence Gateway
        │     shipment-agent ── get_shipment                    │     (idempotency, retry,     (127.0.0.1:8001/mcp)
        │     policy-agent   ── get_policy(topic)               │      backoff, negative cache)
        │                                                       │
        ├─▶ build_output (Finding + evidence + entities) ───────┘
        ▼
    Verifier (không gọi tool) ── PASS hoặc hạ cấp needs_investigation
        │
        ▼
 outputs/<case_id>.json + traces/trace.jsonl  (CLI ghi case_finalized)
```

Nếu một lời gọi tool vẫn lỗi sau mọi lần retry, `gateway.call` raise `GatewayError`; CLI bắt lỗi,
ghi output fallback `insufficient_evidence` cho đúng case đó rồi chạy tiếp các case khác.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input JSON): `case_id`, `customer_message`, `referenced_order_ids`, `received_at` | Đọc lời khách bằng regex (`read_claim`) chỉ để **chọn agent**, không lấy số liệu khách khai; giao việc (`task_assigned`); chọn nhánh theo ý chính + `order_status`; ghép `Finding` thành output. **Không gọi tool.** | Output nháp gửi verifier; `task_assigned` với `LOOKUP_ORDER`, `CHECK_PAYMENTS`, `CHECK_SHIPMENT`, `CHECK_REFUNDS`, `POLICY_<TOPIC>`, `VERIFY_OUTPUT` |
| Order/item | `order_id` = `referenced_order_ids[0]` | Gọi `get_order`; nếu `found=false` dừng ngay. Gọi `get_order_items` khi ý chính cần tiền hàng, seller hoặc hạn bàn giao (`PAYMENT`, `DELIVERY`, `UNAVAILABLE`, `UNKNOWN`). Ghi `order_ids`, `item_ids`, `seller_ids`. **Tool: `get_order`, `get_order_items`.** | `handoff` `ORDER_FOUND_<STATUS>` hoặc `ORDER_NOT_FOUND`; trả `(order, items)` |
| Payment | `order_id` | Gọi `get_payments`, giữ các lần `status=captured`, ghi `payment_references`. Luật: trùng (cùng `authorization_id` + số tiền), thu thừa (tổng capture > tiền hàng + phí ship), trả nhiều phần hợp lệ (tổng khớp). **Tool: `get_payments`.** | `handoff` `CAPTURES_<n>`; trả danh sách capture |
| Shipment | `order_id` | Gọi `get_shipment`, ghi `shipment_ids`. Cung cấp `delivered_at`, `estimated_delivery_date`, `handed_to_carrier_at`, `carrier_id`. **Tool: `get_shipment`.** | `handoff` `SHIPMENT_<STATUS>` hoặc `SHIPMENT_NOT_FOUND` |
| Refund | `order_id` (chỉ khi ý chính là `REFUND` và đơn `canceled`) | Gọi `get_refunds`, lấy refund mới nhất; `failed` → phát lại, `pending` → so `received_at` với `expected_by`. **Tool: `get_refunds`.** | `handoff` `REFUNDS_<n>` |
| Policy | `topic` ∈ `refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources` | Lấy luật nghiệp vụ quyết định số tiền hoàn, bên chịu trách nhiệm, nguồn được tin khi xung đột. **Tool: `get_policy`.** | `handoff` `POLICY_<TOPIC>_LOADED`; `policy_decided` `DATA_CONFLICT_RESOLVED` khi xử lý xung đột nguồn |
| Verifier | Output nháp + danh sách ref đã nhận trong case + entity đã thấy | Kiểm các invariant ở mục 6; không qua thì hạ cấp. **Không gọi tool.** | `verification_completed` `PASS` hoặc `DOWNGRADED_<LÝ_DO>` kèm `evidence_refs` |

Quyền gọi tool là tối thiểu: không agent nào gọi tool của agent khác. `get_seller`, `get_customer`,
`get_product` không được dùng vì không có luật nghiệp vụ nào cần chúng (seller id đã có trong
`get_order_items`). Không có agent nào gọi tool với id đoán: đơn `unavailable` trả `items: []` thì
`seller_ids` để rỗng, không gọi `get_seller`.

## 3. Giao tiếp giữa các agent

- **Envelope:** các agent là hàm `async` trong cùng tiến trình, chia sẻ một `CaseContext` cho mỗi
  case: `case`, `gateway`, `trace`, `evidence` (tool → envelope), `used_refs`, `entities`,
  `data_conflicts`, `refund_ids`. Agent chuyên trách trả dữ liệu đã lọc (`order`, `items`,
  `captures`, `shipment`, `refunds`, `policy`); hàm luật `decide_*` trả một `Finding`
  (`primary_issue`, `case_status`, `confidence`, `cause_code`, `responsible`, `refund_lines`,
  `actions`, `policy_topic`).
- **Correlation:** mọi lời gọi tool và mọi sự kiện trace đều mang `case_id` của case đang xử lý;
  `CaseContext` được tạo mới cho mỗi case và không dùng lại.
- **Điều kiện handoff / chọn nhánh** (trong `solve_case`):

  | Điều kiện | Nhánh |
  | --- | --- |
  | không có `referenced_order_ids` | `insufficient_evidence`, không gọi tool |
  | `get_order` trả `found=false` | `insufficient_evidence`, dừng |
  | ý chính `REFUND` và đơn `canceled` | refund-agent → policy `refund_sla` (không có refund thì sang nhánh huỷ) |
  | ý chính `REFUND`/`CANCELED` và đơn `canceled` | payment-agent → policy `refund` |
  | đơn `unavailable` | payment-agent → policy `refund` |
  | ý chính `DELIVERY` | shipment-agent → policy `late_delivery` (+ `data_sources` khi xung đột) |
  | ý chính `PAYMENT` | payment-agent → policy `payments` |
  | ý chính `UNKNOWN` | suy ra từ `order_status` (`canceled`/`unavailable`/còn lại → `PAYMENT`) |
  | ý chính mâu thuẫn trạng thái đơn | `unsupported_claim` |

- **Timeout:** mỗi lời gọi tool có `call_timeout` 60 s trong `RetryPolicy`; timeout được xếp là
  lỗi tạm thời và retry như 5xx.
- **Tránh vòng lặp:** luồng là một DAG cố định: mỗi agent được giao **nhiều nhất một lần** mỗi
  case (riêng policy-agent có thể được giao 2 lần với 2 topic khác nhau), không agent nào giao việc
  ngược cho agent khác. Nhánh `REFUND` không có refund chỉ chuyển một chiều sang nhánh huỷ.
- **Trace:** chỉ ghi sự kiện quan sát được (`task_assigned`, `tool_result_consumed`, `handoff`,
  `policy_decided`, `verification_completed`) với `decision_code` và `evidence_refs`; không ghi lời
  khách, prompt hay suy luận.

## 4. Evidence lifecycle

1. **Validate:** `EvidenceGateway.call` kiểm envelope theo `mcp-evidence-response-v1.schema.json`
   (`Contracts.validate_evidence`); sai contract → `ErrorKind.INVALID_RESPONSE`, không retry, dữ
   liệu không được dùng.
2. **Lưu:** `CaseContext.fetch` lưu envelope vào `evidence[tool]` (policy theo
   `get_policy:<topic>`) và thêm `evidence_ref` vào `used_refs` (không trùng, giữ thứ tự).
3. **Consume:** ngay khi agent nhận evidence để dùng, `fetch` emit `tool_result_consumed` với
   `actor` = agent, `tool_name`, `evidence_refs=[ref]`. Workflow chỉ gọi tool mà nhánh đã chọn cần,
   nên mọi ref nhận được đều là ref dùng cho kết luận.
4. **Map vào output:** `evidence_refs` của output = `used_refs`; verifier kiểm mọi ref trong output
   thuộc `used_refs` của case này. Evidence `found=false` vẫn được trích dẫn như bằng chứng của sự
   vắng mặt.
5. **Không tái sử dụng giữa các case:** `CaseContext` mới cho mỗi case; sau mỗi case CLI gọi
   `gateway.forget_case(case_id)` để xoá cache idempotency của case đó. Không có ref nào tự tạo,
   sửa hay chép.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc | Không trace prompt; ghi `provider` vào attributes nếu cần |
| Source conflict | Không: dữ liệu không lỗi, chỉ lệch nhau giữa hai nguồn | policy-agent gọi `get_policy(data_sources)`, dùng nguồn được tin (hiện là shipment/carrier tracking), ghi `data_conflicts` (`field`, `sources`, `selected_source`, `resolution_code`) và giảm confidence 0,9 → 0,85 | `policy_decided` `DATA_CONFLICT_RESOLVED` kèm ref policy |
| Invalid specialist result | Không: kết quả sai do luật, gọi lại cho cùng kết quả (idempotent) | Verifier hạ cấp: `case_status=needs_investigation`, confidence ≤ 0,3, hoàn 0 BRL, `ESCALATE_TO_MANUAL_REVIEW`, thêm cause `VERIFIER_<LÝ_DO>` | `verification_completed` `DOWNGRADED_<LÝ_DO>` |

Ngoài ra, khi evidence có nhưng thiếu mốc cần cho luật (chưa có ngày giao, thiếu ngày bàn giao) hoặc
refund ở trạng thái lạ, hàm luật tự trả `insufficient_evidence`/`needs_investigation`, confidence
0,3–0,5, không đoán.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Đo thực tế trên 100 case
(`results/runs.csv`): `fault=0.05` → 11 retry, 0 fallback; `fault=0.2` → 89 retry, 3 fallback.

Retry phải có giới hạn và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

`verify()` chạy trên output nháp trước khi trả về; mọi kiểm tra đều quan sát được trong code:

| Invariant | Mã khi vi phạm |
| --- | --- |
| Schema: output dựng từ `build_output` theo `l3a-output-v2`; CLI validate lại trước khi ghi | lỗi `ContractError` ở CLI |
| Tổng `refund_lines[].amount_brl` = `recommended_refund_brl` (làm tròn 2 chữ số) | `REFUND_TOTAL_MISMATCH` |
| `no_action` thì không hoàn tiền | `NO_ACTION_WITH_REFUND` |
| `action_required` thì có ít nhất một `resolution_actions` | `ACTION_REQUIRED_WITHOUT_ACTION` |
| `insufficient_evidence` thì hoàn 0 và confidence ≤ 0,5 | `INSUFFICIENT_EVIDENCE_TOO_CONFIDENT` |
| `confidence` trong [0, 1] | `CONFIDENCE_OUT_OF_RANGE` |
| Evidence ownership: có ít nhất một ref, mọi ref thuộc `used_refs` của **case này** | `UNKNOWN_EVIDENCE_REF` |
| Entity scope: `order_ids` nằm trong `referenced_order_ids` của case | `ENTITY_OUT_OF_SCOPE` |
| Claim linkage tiền: `entity_id` của mỗi dòng hoàn là entity thấy trong evidence (order, payment reference) hoặc `refund_id` trả về từ `get_refunds` | `REFUND_ENTITY_UNKNOWN` |

Responsibility/action consistency được bảo đảm khi tạo `Finding`: mỗi `primary_issue` đi kèm cố
định một `case_status`, bên chịu trách nhiệm và hành động (ví dụ `late_delivery_seller` → seller
lấy từ `get_order_items`, `REFUND_FREIGHT_VALUE`). Confidence: 0,95 khi luật khớp trực tiếp
evidence; 0,8–0,9 cho kết luận không hoàn tiền (`refund_pending`, `valid_split_payment`, `unsupported_claim`); 0,85 khi phải chọn giữa hai nguồn lệch nhau; ≤ 0,5 khi
cần người xem; 0,2–0,3 cho `insufficient_evidence`.

## 7. Reproducibility

- **Model/config:** không dùng LLM (`LLM_PROVIDER` để trống); toàn bộ quyết định là luật
  deterministic trong `workflow.py`. `MCP_ENDPOINT=http://127.0.0.1:8001/mcp`, key trong `.env`
  (không commit).
- **Dữ liệu:** `day26-cases-v2.zip` (SHA-256 kiểm trong script) + Olist Kaggle, ghép bằng
  `day24 build-world` (kiểm mã băm), 100 case `olist-v2`.
- **Dependency:** Python 3.12 trong `.venv`, cài `pip install -e ".[dev]"` theo `pyproject.toml`.
- **Concurrency:** case chạy tuần tự, lời gọi tool trong case tuần tự; không giới hạn song song
  nào khác.
- **Ngẫu nhiên:** workflow không dùng random. Chỉ jitter của backoff và lỗi tiêm `--fault-rate`
  là ngẫu nhiên, nên `retries`/`fallback_cases` thay đổi giữa các lần chạy có lỗi; output ở
  `fault=0` lặp lại được (trừ `evidence_ref` do server cấp mới mỗi lần khởi động).
- **Lệnh chạy:**

  ```sh
  day24 mock-server                 # terminal riêng, không --fault-rate cho lần chấm
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv 2A202603815
  ```

- **Tài nguyên:** CPU, khoảng 351 lời gọi MCP cho 100 case, chạy trong vài giây ở `fault=0` và
  khoảng 1 phút ở `fault=0.2` do backoff.

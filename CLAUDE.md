# CLAUDE.md — Garmin Coach MCP

คำแนะนำสำหรับ Claude Code ที่ทำงานต่อใน repo นี้ ตอบผู้ใช้เป็นภาษาไทย ส่วนโค้ด, commit message และ docstring ให้เขียนเป็นภาษาอังกฤษ

## โปรเจกต์นี้คืออะไร

Remote MCP server แบบ **อ่านอย่างเดียว** สำหรับโค้ชวิ่งส่วนตัว
ดึงข้อมูลจาก **Garmin Connect Personal API (ทางการ)** แล้ววิเคราะห์ไฟล์ .FIT รายวินาทีด้วยโค้ด
deploy บน **Vercel** (Python, stateless) และผู้ใช้เพิ่มเป็น custom connector ใน claude.ai เพื่อใช้ได้จากมือถือหลังวิ่ง

ผู้ใช้ปลายทางคือนักวิ่งคนเดียว (single-user) ใช้กับ Claude Project "วิ๊ง" ซึ่งมี 2 routine:

- **Routine 1 (ก่อนวิ่ง):** อ่าน target ของ workout วันนี้ เทียบกับ 2–3 ครั้งก่อนที่เป็นประเภทเดียวกัน แล้วแนะนำ pace/HR ราย step
- **Routine 2 (หลังวิ่ง):** วิเคราะห์ 9 หัวข้อ เรียงตามนี้: Pace, Heart Rate, Stride Length, Run Cadence, Vertical Ratio,
  Vertical Oscillation, Ground Contact Time, Respiration Rate, Run/Walk แต่ละหัวข้อต้องมี mean, min/max, SD,
  ครึ่งแรกเทียบครึ่งหลัง, ราย km และนาทีที่ผิดปกติ รวมถึงความสัมพันธ์ข้ามหัวข้อ เช่น decoupling หรือ cadence/GCT ที่เปลี่ยนเมื่อล้า
- ผู้ใช้หยุดกินน้ำทุก 20–30 นาที ช่วงหยุดเหล่านี้ต้องแยกออก ห้ามนับปนในค่า pace

**หลักสำคัญ:** ห้ามเดาตัวเลข ถ้า field ไหนไม่มีในไฟล์ ให้ตอบ `available: false` พร้อมเหตุผล

## โครงสร้าง

```
app.py                         Vercel entrypoint (pyproject [tool.vercel] entrypoint = "app:app")
garmin_coach_mcp/
  http_app.py                  ASGI แบบไม่ใช้ framework: routing + auth (fail closed) + body limit
  mcp_server.py                MCP JSON-RPC เขียนเอง แบบ stateless (Streamable HTTP, ตอบเป็น JSON เท่านั้น ไม่มี SSE/session)
  tools.py                     นิยาม tool 7 ตัว + handler (ติด readOnlyHint ทุกตัว)
  garmin.py                    GarminService: ห่อ client ทางการ, cache token/ไฟล์ใน memory และ /tmp, retry เมื่อเจอ 401
  fit_parse.py                 .zip/.fit → ParsedActivity (แปลงหน่วยแล้ว, ตัด pause ออกจาก timer)
  analysis.py                  RunAnalysis: สถิติทุกหัวข้อ, anomalies, per-km, run/walk/stop, decoupling, laps เทียบ target
tests/
  make_fixture.py              สร้าง FIT จำลองด้วย fit-tool: tempo 45 นาที, หยุดที่ 22:00, เดินที่ 35:00, pause ที่ 30:00
  test_server.py               test ของ parse, analysis, tools (ใช้ FakeService), JSON-RPC และ HTTP auth
```

## คำสั่ง

```bash
pip install -e ".[dev]"            # ต้องใช้ Python >= 3.12
python tests/make_fixture.py       # สร้าง tests/fixtures/tempo.zip (อยู่ใน gitignore; pytest สร้างให้เองถ้ายังไม่มี)
pytest -q                          # ต้องผ่านทุกข้อก่อน commit
MCP_AUTH_TOKEN=$(python -c "print('a'*48)") uvicorn app:app --port 8765   # รันทดสอบในเครื่อง
curl -s -X POST localhost:8765/mcp -H "Authorization: Bearer <token>" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Tools ปัจจุบัน

`list_runs`, `analyze_run`, `get_run_plan`, `compare_runs`, `get_run_streams`, `get_readiness`, `get_hr_zones`

ถ้าเพิ่ม tool ต้องทำครบ 3 อย่าง:

1. เพิ่ม handler และ entry ใน `TOOLS` (`tools.py`)
2. ใส่ `inputSchema` ที่มี `additionalProperties: false`
3. เพิ่ม test และอัปเดตเซ็ตชื่อ tool ใน `test_jsonrpc_protocol`

## Garmin Personal API (จาก `garmin_personal_api/client.py` v1.1.0)

- **Base URL:** `https://personal.connectapi.garmin.com`
- **ขอ token:** `POST /personalapitoken-service/personal-api/personal-api-key/token` พร้อม header `Authorization: ApiKey <key>`
  ได้ JWT กลับมา มีอายุ 24 ชม. และไม่มี refresh token
- **endpoint ที่ใช้:**
  - `search_activities`
  - `get_activity`
  - `get_activity_workouts`
  - `download_activity` (ได้ ZIP ที่มี .fit อยู่ข้างใน)
  - `get_daily_sleep`, `get_daily_hrv`, `get_daily_hrv_summaries`, `get_daily_body_battery`, `get_daily_summaries`
  - `get_heart_rate_zones`, `get_daily_vo2_max`
- **อ่านอย่างเดียว:** Personal API เขียนข้อมูลไม่ได้ ส่ง workout หรือ course ไปที่นาฬิกาก็ไม่ได้ (ฟีเจอร์นั้นอยู่ใน Training/Courses API ของ tier ธุรกิจ)
- **ยังยืนยันไม่ได้:** มีรายงานว่าไฟล์ .FIT ที่ส่งผ่าน API ของ Garmin ถูกตัด field บางส่วนออก ยังไม่รู้ว่าจะกระทบ running dynamics หรือ respiration หรือไม่
- **Schema JSON ของ `search_activities`** เดามาจากชื่อ key ของ Garmin Connect (`activityId`, `startTimeLocal`, `averageSpeed`, `averageHR` …)
  ตรวจกับ response จริงเมื่อมีโอกาส ฟังก์ชัน `_activity_row` เขียนให้รับมือกับ key ที่ขาดไว้แล้ว

## หน่วยและแกนเวลา (ห้ามเปลี่ยนโดยไม่อัปเดต test)

- **การแปลงหน่วยทำที่ `fit_parse.py` ที่เดียว:**
  - `cadence_spm = (cadence + fractional_cadence) * 2`
  - VO: มม. → ซม.
  - step_length: มม. → ม.
  - GCT: ms
  - balance: % ของเท้าซ้าย
  - respiration: brpm
- **เวลาที่รายงาน** เป็น `timer_s` (ตัดช่วง pause ออกแล้ว) แสดงเป็น `mm:ss` ส่วน `t_s` คือ wall clock
- **กฎแยก stop/walk/running** (ค่าคงที่อยู่บนสุดของ `analysis.py`):
  - **Stop:** speed < 0.5 m/s ต่อเนื่อง ≥ 5 วินาที
  - **Walk:** cadence < 140 spm ต่อเนื่อง ≥ 10 วินาที
  - **Running:** ทุกช่วงที่เหลือ
  - pace ใช้ rolling mean 10 วินาทีเฉพาะช่วง running
- **main set:** ถ้า lap มีทั้ง warmup/cooldown และ active/interval ค่า halves, decoupling และฟอร์มจะคำนวณเฉพาะ main set

## ความปลอดภัย (ห้ามลดระดับ)

- **ไม่ hardcode, log หรือส่ง secret กลับใน response**
  - Garmin key อ่านจาก env `GARMIN_PERSONAL_API_KEY` เท่านั้น
  - `/health` ตอบได้แค่ boolean
- **`MCP_AUTH_TOKEN` ต้องยาวอย่างน้อย 32 ตัวอักษร**
  - ถ้าไม่มี server ต้องตอบ 503 (fail closed)
  - เทียบ token ด้วย `hmac.compare_digest`
  - รับ token ผ่าน header เท่านั้น: `Authorization: Bearer` หรือ `X-API-Key`
  - ห้ามรับ token ผ่าน URL path หรือ query string (จะไปโผล่ใน access log) — ผู้ใช้สั่งเอาออกแล้ว
- **ห้ามเพิ่ม tool ที่เขียนข้อมูล** และห้ามเรียก API ที่ไม่ใช่ Personal API ทางการ เช่น `garminconnect` หรือ `garth` ที่ login ด้วยรหัสผ่าน
- **Error จาก tool** ต้องคืนเป็น `isError: true` พร้อมข้อความที่อ่านเข้าใจได้ ห้ามส่ง stack trace ให้ client (stack trace ไปอยู่ใน log ของ Vercel ได้)
- **ห้าม commit:** `.env`, ไฟล์ .FIT ของผู้ใช้จริง หรือข้อมูลสุขภาพจริง ส่วน fixture ต้องเป็นข้อมูลจำลองเท่านั้น

## สถานะและงานค้าง

- [x] โค้ด v0.1.0 และ test 10 ข้อผ่าน, ทดสอบด้วย uvicorn ในเครื่องแล้ว
- [ ] **Deploy Vercel:** team `tanapong`
  - import จาก repo นี้
  - ผู้ใช้ต้องตั้ง env เอง ได้แก่ `GARMIN_PERSONAL_API_KEY`, `MCP_AUTH_TOKEN` และ `USER_TZ=Asia/Bangkok` (ถ้าต้องการ)
  - ห้ามขอค่า secret จากผู้ใช้ในแชท และห้ามตั้งค่าแทนผู้ใช้
  - ปิด Deployment Protection สำหรับ production ไม่อย่างนั้น Claude จะเรียก endpoint ไม่ได้
- [ ] **ยืนยัน layout ของ Vercel:** ใช้ `pyproject.toml` + `[tool.vercel] entrypoint` + `vercel.json` (`functions["app.py"].maxDuration=60`)
  ต้องยืนยันกับ build จริง ถ้า build fail ให้ดู build log ก่อนแก้
- [ ] **ตรวจกับข้อมูลจริง:** เรียก `analyze_run` กับกิจกรรมจริงแล้วดู `summary.fields_missing`
  และเทียบค่า avg pace, HR และ cadence กับที่ Garmin Connect แสดง
- [ ] **ตรวจ schema จริง** ของ `search_activities`, `get_activity_workouts` และ readiness endpoints แล้วปรับการ trim/pick key
- [ ] **ตรวจ Run/Walk:** ดูว่า FIT จริงมี field `activity_type` ใน record หรือ event ที่บอก Run/Walk ของนาฬิกาหรือไม่ ถ้ามีให้ใช้แทนกฎจาก cadence
- [ ] (ทางเลือก) **OAuth 2.1** ถ้าบัญชี claude.ai ยังไม่มี request headers (ตอนนี้ไม่มีทางสำรองอื่น)
- [ ] (ทางเลือก) **Rate limiting** และ CI ด้วย GitHub Actions ที่รัน pytest

## แนวทางการทำงาน

- **วิเคราะห์ก่อนแก้:** อธิบายสาเหตุของปัญหาก่อนเสนอทางแก้และโค้ด
- **ทำเฉพาะที่ผู้ใช้สั่ง** ไม่แก้เกินขอบเขต
- **ต้องขออนุญาตผู้ใช้ก่อน:** deploy, สร้าง/ลบ project บน Vercel, push ขึ้น branch `main` หรือเปลี่ยน env var
- **การแก้ analysis:** เพิ่มหรือปรับ scenario ใน `tests/make_fixture.py` และใส่ assert ที่ตรวจตัวเลขได้จริง

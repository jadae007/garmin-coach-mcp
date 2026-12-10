# Garmin Coach MCP

MCP server แบบ **อ่านอย่างเดียว** สำหรับวิเคราะห์การวิ่ง ดึงข้อมูลผ่าน **Garmin Connect Personal API (ทางการ)**
โดยใช้ไลบรารีของ Garmin เอง (`garmin-connect-personal-api-python`, `garmin-fit-sdk`)
และ deploy เป็น remote MCP บน Vercel ให้ใช้ได้จาก claude.ai เว็บ, desktop และมือถือ

## Tools

| Tool | ใช้ทำอะไร |
|---|---|
| `list_runs` | รายการวิ่งตามช่วงวันที่ (ค่าเริ่มต้นย้อนหลัง 6 สัปดาห์) กรองตามชื่อ/ประเภทได้ |
| `analyze_run` | ดาวน์โหลด .FIT แล้ววิเคราะห์ข้อมูลรายวินาทีครบ 9 หัวข้อ: mean/median/min/max(+นาที)/SD, ครึ่งแรกเทียบครึ่งหลัง (ทั้งกิจกรรมและ main set), ช่วงผิดปกติ, ราย km, aerobic decoupling, ฟอร์มช่วงแรกเทียบช่วงท้าย, ช่วงเดิน/หยุด/pause พร้อมสาเหตุที่เป็นไปได้, % เวลาที่อยู่ใน target ของแต่ละ lap |
| `get_run_plan` | structured workout และ target pace/HR ของแต่ละ step |
| `compare_runs` | เทียบ 1–6 กิจกรรมแบบย่อ (ใช้ main set ถ้ามี warm-up/cool-down) |
| `get_run_streams` | ค่าดิบเป็นคอลัมน์ ใช้เจาะดูช่วงเวลาที่ต้องการ |
| `get_readiness` | sleep, HRV (+7 วัน), body battery, daily summary |
| `get_hr_zones` | โซนหัวใจ |

ทุก tool ติด `readOnlyHint` และ Personal API เองก็เขียนข้อมูลไม่ได้

## ความปลอดภัย

- **Garmin key** อ่านจาก env `GARMIN_PERSONAL_API_KEY` เท่านั้น ไม่อยู่ในโค้ด ไม่ถูก log และไม่ส่งกลับใน response
- **Endpoint ต้องยืนยันตัวตน** ด้วย `MCP_AUTH_TOKEN` (ยาวอย่างน้อย 32 ตัวอักษร) ถ้าไม่ได้ตั้งไว้ server จะปฏิเสธทุก request (503)
  - วิธีที่ดีกว่า: ส่ง header `Authorization: Bearer <token>` หรือ `X-API-Key: <token>`
  - วิธีสำรองสำหรับ client ที่ส่ง header ไม่ได้: ใส่ token ไว้ใน URL เป็น `/mcp/<token>` ข้อเสียคือ URL อาจไปโผล่ใน access log ได้ ถ้าหลุดให้เปลี่ยน token ทันที
- **รีเซ็ตได้ทันที:** ลบ Personal API key ใน Garmin Connect หรือเปลี่ยน `MCP_AUTH_TOKEN` แล้ว redeploy
- **Cache:** token 24 ชม. และไฟล์กิจกรรมเก็บไว้ใน `/tmp` ของ function instance (Vercel แยกให้ต่อ project)

## Deploy บน Vercel

1. **สร้าง Personal API key:** เข้า Garmin Connect บนเว็บ → Settings → Personal API Key → Create Key แล้วเลือกอายุ key (แนะนำ 90 วัน) หน้าเว็บจะแสดง key ครั้งเดียว ให้คัดลอกเก็บไว้ทันที
2. **สร้าง auth token** ด้วยคำสั่ง `openssl rand -hex 32`
3. **Deploy:** push repo นี้ขึ้น GitHub แบบ private แล้ว import ใน Vercel หรือรัน `vercel deploy --prod` จากโฟลเดอร์นี้
4. **ตั้ง env:** ไปที่ Vercel → Project → Settings → Environment Variables (เลือก Production) แล้วตั้งค่า
   - `GARMIN_PERSONAL_API_KEY` = key จากข้อ 1
   - `MCP_AUTH_TOKEN` = token จากข้อ 2
   - `USER_TZ` = `Asia/Bangkok` (ไม่ใส่ก็ได้)

   ตั้งเสร็จแล้วกด Redeploy
5. **ตรวจสอบ:** เปิด `https://<project>.vercel.app/health` ต้องเห็น `auth_configured: true` และ `garmin_key_configured: true`
6. **เพิ่มใน Claude:** ไปที่ claude.ai → Customize → Connectors → Add custom connector
   - URL: `https://<project>.vercel.app/mcp`
   - Authentication: No sign-in แล้วเพิ่ม Request header `authorization` = `Bearer <MCP_AUTH_TOKEN>`
   - ถ้าบัญชีไม่มีตัวเลือก Request headers (ยังเป็น beta) ให้ใช้ URL `https://<project>.vercel.app/mcp/<MCP_AUTH_TOKEN>` แทน
7. **Vercel Deployment Protection:** ถ้าเปิดไว้ Claude จะเรียก production URL ไม่ได้ ให้ปิดเฉพาะ production เพราะ endpoint มี token ป้องกันอยู่แล้ว

## เมื่อ key หมดอายุ

key ใช้ได้ 30–365 วันตามที่เลือก และ Garmin ส่งอีเมลเตือนก่อนหมดประมาณ 1 สัปดาห์
เมื่อหมด ให้สร้าง key ใหม่ → อัปเดต `GARMIN_PERSONAL_API_KEY` → Redeploy
ระหว่างที่ยังไม่ได้อัปเดต tool จะตอบกลับว่า `HTTP 401` พร้อมคำแนะนำ

## พัฒนา / ทดสอบ

```bash
pip install -e ".[dev]"
python tests/make_fixture.py    # สร้างไฟล์ FIT จำลอง (tempo 45 นาที มีหยุดกินน้ำ เดิน และกด pause)
pytest -q
MCP_AUTH_TOKEN=$(openssl rand -hex 32) uvicorn app:app --port 8000
```

## ข้อจำกัดที่รู้แล้ว

- **ยังไม่ได้ทดสอบกับบัญชี Garmin จริง:** test ทั้งหมดใช้ FIT จำลอง ครั้งแรกที่ deploy ให้เรียก `analyze_run` กับกิจกรรมจริง แล้วดู `fields_missing`
- **บาง field อาจไม่มาทาง API:** มีรายงานว่าไฟล์ที่ได้จาก API ของ Garmin ถูกตัด field บางส่วน ถ้า running dynamics หรือ respiration ไม่มี tool จะบอก `available: false` จะไม่เดาค่าให้
- **การแยก run/walk ใช้กฎจาก cadence:** cadence < 140 spm ต่อเนื่อง ≥ 10 วินาที นับเป็นเดิน ส่วนการหยุดคือ speed < 0.5 m/s ต่อเนื่อง ≥ 5 วินาที ไม่ใช่ค่า Run/Walk ที่นาฬิกาคำนวณเอง
- **ไม่มี rate limiting ฝั่ง server:** ป้องกันด้วย token อย่างเดียว

# ComMarker Omni X USB protocol reference

The board inside the ComMarker Omni X is a BSL "LCS2.1" (USB `04B4:1004`, "SEA-LASER"). This file describes every packet seen between ComMarker Studio and the board, and how `ece453lab/bsl.py` uses them.

**Sources:** the 7 captures in this folder (`omnix_session1/2/3_70mm`, `omnix_focus/focus2`, `fresh_start_20261207_172534`). That is about 94,000 command packets and 76,000 data packets. The investigation history is in `PROTOCOL_NOTES.md`.

**How sure each part is**, marked in the tables:
- **V** = verified: `bsl.py` re-creates ComMarker's bytes exactly (`py -m ece453lab.bsl selftest`) and it works on the real laser.
- **O** = observed: seen in the captures, and the meaning is inferred from when it happens.
- **?** = unknown: we copy ComMarker's bytes and don't know what they mean.

All multi-byte numbers are **big-endian** unless marked LE. Byte offsets count from the start of the packet, including the `fe ff` header.

---

## 1. USB transport

| Item | Value |
|---|---|
| Device | VID `04B4` (Cypress), PID `1004`, product "SEA-LASER" |
| Windows driver | Cypress **CYUSB3** (installed by `CypressDriverInstaller.exe` in the ComMarker folder), interface GUID `{AE18AA60-7F6A-11d4-97DD-00010229B959}` |
| Access | `CreateFileW` on the device-interface path, then `DeviceIoControl` with the CyAPI IOCTLs: `IOCTL_ADAPT_SEND_NON_EP0_DIRECT` (bulk transfers, 38-byte `SINGLE_TRANSFER` header with the endpoint at byte 13), `ABORT_PIPE`, `RESET_PIPE`, `GET_DRIVER_VERSION` (1.3.3.231 on the lab PC) |
| Only one user | Only one program can hold the device at a time. If ComMarker has it open, `CreateFileW` fails with error 5 or 32 |

Two channels, all bulk:

| Channel | OUT (host → board) | IN (board → host) | Used for |
|---|---|---|---|
| **Command** | EP `0x06` | EP `0x88` | One request, one reply: status, setup, start/stop |
| **Data** | EP `0x02` | EP `0x84` | Job records (moves, laser settings, Z moves), each packet ACKed |

Every OUT packet gets exactly one IN reply on the matching channel. The host writes, then reads.

**Flow control:** when the board's job buffer is full, it NAKs the data OUT endpoint at USB level. The write then waits until there is space. `bsl.py` uses a 30 s timeout for data writes. Status bytes [20:24] show how much space is left (section 5).

---

## 2. Framing (both channels) — V

```
offset  0    1    2    3    4    5    6 ...          L-1
       fe   ff  [len u16  ]  b4   b5  [payload ...]  chk
```

| Field | Meaning |
|---|---|
| `fe ff` | Magic |
| `len` | Length of the **whole** packet, including the header and the checksum (u16 BE) |
| `b4` | Command channel: `0x80` in requests and replies. Data channel: the **sequence number** |
| `b5` | `0x00` = request / data packet, `0x01` = reply / ACK. Special replies: `0x03` (sync reply), `0xf3` (data rejected) |
| payload | Command: a u16 command code at [6:8], then arguments. Data: records (section 6) |
| `chk` | `(d[6] + d[7] + d[L-4] + d[L-3] + d[L-2]) & 0xFF`, where `L` = packet length. Only those 5 bytes count. Checked against every framed packet in all 7 captures: 0 mismatches |

**Sizes seen:** command requests are 20 bytes (24 for `fffb`, 30 for `aaca`), zero-padded. Replies are 20 bytes unless noted. Data packets are up to **494 bytes** (a few were 498 or 506; `bsl.py` keeps to 494).

### The one unframed packet: sync — V
On connect, ComMarker first sends a **raw 12-byte** packet on EP `0x06`, with no `fe ff` header:
```
01 23 00 00 00 00 00 00 00 00 00 00
```
The board answers with a framed reply, `b4 = 00`, `b5 = 03`:
```
fe ff 00 14 00 03 fa 01 00 00 00 00 00 00 00 00 00 00 00 fb
```

---

## 3. Command channel

### 3.1 Request and reply format
```
request : fe ff | len | 80 00 | cmd u16 | args ... zero pad | chk
reply   : fe ff | len | 80 01 | cmd u16 (echo) | data ... | chk
```
For most commands the reply data is all zeros. That just means OK. `bsl.py` checks that `b5 = 01` and that the command code is echoed.

### 3.2 All commands seen

| Cmd | Args (after the command code) | Reply data | What it does | Sure? |
|---|---|---|---|---|
| `aa05` | none | 32 bytes of status (section 5) | **Status poll.** ComMarker polls it about 10 times a second the whole time it is connected | V |
| `fff1` | none | `04 00 ...` | Device info (always `04`) | O |
| `f0f0` | none | 54 bytes: `00 00 14 03` + 12-byte **serial** `41 89 19 89 00 43 c9 9e 87 93 31 23` + zeros + `01 12 00 03 00 01 20 25 10 0e 00` | Device info / serial. The tail looks like a version and a date (2025-10-14?) | O |
| `fffb` | `01 <sub>` (24-byte packet) | depends on `sub` | Info registers, read in the order `09 11 10 10 09 01 02 03 04 05 11 06`: `09` → `60`; `10` → `80`; `11` → serial + `14 03`; `01` → ASCII `"0002"`; `05` → ASCII `"0000"` + `25 30 34 58`; `06` → 10 random-looking bytes (licence blob?); `02`–`04` → zeros | O |
| `aa10` | `00 01` or `00 03` | zeros | **Mode.** `0003` = accept job data (state → `03`). `0001` = stop accepting / back to idle (state → `01`). Sent around every data transfer | O |
| `aa34` | none | zeros | Part of session setup. After a power-on, `aa10 0001` + `aa34` takes the state from `00` to `01` | ? |
| `aa2e` | `01` | zeros | Session setup, sent once | ? |
| `aaca` | 20 bytes: `00 00 FF 00 00 00 09 60 00 00 01 e0 00 00 01 e0 00 00 09 60` (30-byte packet) | zeros | Timing parameters? `0x960` = 2400, `0x1e0` = 480. `FF` = `01` in session setup, `00` at each job start | ? |
| `aac0` | `<sub> <ctr> a5 5a <4 bytes> <flag u16>` | zeros | **Pass-through to the laser source.** `ctr` counts up from `0x0a` for each `aac0`. `sub 0c` + `05 82 05 c2` + flag `0001` = **arm** before a job, flag `0000` = **disarm** after it. `sub 0a` + `03 80 02 0a` + flag `0000` = sent when stopping | O |
| `aa24` | `00 00 00 00 03 e8` | zeros | **Start the job** (after the job header packet). `0x3e8` = 1000 | O |
| `aa2c` | none | zeros | **End the job** / release (after a preview stop, a mark, or an abort) | O |
| `aac1` | `<sub> <ctr> [modbus]` | see 3.4 | **Pass-through to the RS485 Modbus height sensor** in the head (autofocus) | V |
| `aa22` | `00 00 00 00 00 80 00 00 [00 80]` | zeros | Seen twice, only in session 3, right after ComMarker was switched to **lens A (70 × 70)**. Afterwards status byte [29] = `0x80`, and it stayed so (it is `0x80` in the later focus captures too). Probably a lens / field setting saved on the board | O |
| `aae0` | none | `00 00 00 00 00 00 00 7f ff ff 00 ...` (24 B) | Start of the memory read (3.5) | O |
| `aae4` | `01 <len u32> <offset u32>` | zeros | Request a memory block | O |
| `aae1` | none | `00 00 02 ...` = ready, `00 00 00` = not yet | Is the block ready? | O |
| `aae5` | `<block# u16>` | `00 00 <len u16> <len bytes>` (up to 494 B) | Fetch the block | O |

### 3.3 Arm, disarm and the laser-source pass-through (`aac0`) — O
`a5 5a` looks like a serial-frame header that the board forwards to the fiber laser source. ComMarker sends exactly these, and `bsl.py` copies them:
```
arm     : aac0 0c <ctr> a5 5a 05 82 05 c2 00 01
disarm  : aac0 0c <ctr> a5 5a 05 82 05 c2 00 00
stop    : aac0 0a <ctr> a5 5a 03 80 02 0a 00 00
```
The Omni X has **no power setting** anywhere in the protocol. The pulse energy comes from frequency and pulse width (record `0218`).

### 3.4 Height sensor (`aac1`, autofocus) — V
The sensor is a Modbus RTU device (address 1) on RS485. The board passes the bytes through.
```
write : aac1 0c <ctr> 01 04 00 00 00 02 71 cb          Modbus "read 2 input registers", CRC-16/Modbus LE
reply : zeros

read  : aac1 04 <ctr>
reply : aac1 <n> 00 <n bytes of the Modbus reply>       n = 0 means no answer yet (ComMarker waits about 200 ms)
        Modbus reply = 01 04 04 <distance u32 BE, in µm> <crc lo> <crc hi>
        e.g. 01 04 04 00 02 c3 08 0b 72  →  0x0002c308 = 181 000 µm = 181.000 mm
        0x7FFFFFFF = nothing in range ("Height out of range")
```
`ctr` counts up from `0x0a`, separately from `aac0`. The focus target is **181.000 mm**: every ComMarker focus ended there.

### 3.5 Memory read (`aae*`), ComMarker's first launch only — O
On its very first launch (session 1, t = 15.8 s), ComMarker reads a 4 KB area:
```
aae0                                   → 00..00 7f ff ff
repeat:
  aae1                                 (not ready)
  aae4 01 <len=000001e0> <offset>      request 480 bytes at offset 0, 0x1e0, 0x3c0, ... 0xd20
  aae1                                 → 00 00 02 (ready)
  aae5 <block#>                        → 00 00 01 e0 <480 bytes>
last block: aae4 01 00000100 00000f00  (256 bytes at 0xf00)   → 0x1000 = 4096 bytes in all
```
It read the same 4 KB about 21 times. The content is mostly zeros, plus a header starting `58 b5 00 10 01 ...`. It **only reads**, and nothing written to the board depends on it. `bsl.py` doesn't use it.

---

## 4. Data channel

### 4.1 Packet and ACK — V
```
data : fe ff | len | seq | 00 | record record ... | 00 (pad) | chk
ack  : fe ff 00 14 | seq | 01 | fa 01 | 00 x 11 | chk            (20 bytes)
```
- `seq` runs 1, 2, ... `0x0f`, then back to 1. Each new connection starts at 1. The ACK repeats `seq`.
- Records are packed back to back. The packet ends with one `00` pad byte before the checksum.
- A record is never split across two packets.

### 4.2 Extra `ff f3` reply after a power-on — V (2026-12-07, corrected)
The **first** data packet after the laser is switched on gets **two** replies on EP 0x84:
```
fe ff 00 14 ff f3 ff ff 00 00 00 00 00 00 00 00 00 00 00 fe        b4 = ff, b5 = f3, payload ffff
fe ff 00 14 01 01 fa 01 00 00 00 00 00 00 00 00 00 00 00 fb        the normal ACK for seq 1, 1.3 ms later
```
The packet is **not** rejected. ComMarker reads EP 0x84 a second time and gets the real ACK. If you stop after the first read, that ACK stays queued and every later read returns the previous packet's ACK ("bad data ACK for seq 2: ...0101fa01..."). The leftover ACKs even carry over into the next connection. `bsl.py` `send_data` reads again after any `ff f3`, and `session_setup` first drains stale replies from EP 0x84 (`drain_data_acks`). Capture: `fresh_start_20261207_172534.pcap`.

---

## 5. Status reply (`aa05`) — 40 bytes

```
fe ff 00 28 80 01 aa 05 | 00 00 | ST | 00 x7 | MV | 00 | FREE(4) | 3f | DOOR | 03 00 00 | LENS | 00 x5 | DONE | 00 x3 | chk
 0  1  2  3  4  5  6  7    8  9   10   11-17   18  19   20-23     24    25    26-28     29     30-34    35    36-38   39
```

| Byte | Values | Meaning | Sure? |
|---|---|---|---|
| [10] | `00` | **Just powered on**, not set up yet (goes to `01` after `aa10 0001` + `aa34`) | V |
| | `01` | **Idle** (Preview, Fire and Focus need this) | V |
| | `03` | Accepting data / armed (`aa10 0003`) | V |
| | `04` | **Running** a job (marking) | V |
| [18] | `01` / `00` | `01` = motion finished, `00` = moving (galvo job or Z move). `09` also seen briefly | O |
| [20:24] | u32 BE | **Free space in the job buffer.** `7f ff ff fc` = empty. It drops as a job is queued (e.g. `00 0a ff fc`) | O |
| [24] | `3f` | Constant | ? |
| [25] | `fd` / `ff` | **Door.** Bit `0x02` set = **open** (`ff`), clear = closed (`fd`). Found by opening and closing the door during `bsl.py watch` | V |
| [26] | `03` | Constant | ? |
| [29] | `00` / `80` | `80` after `aa22` (lens A?), and it stays `80` | O |
| [35] | `00` / `01` | Becomes `01` when the first mark of a session finishes, and stays `01` | O |
| [39] | | Checksum | V |

**How `bsl.py` decides a job has finished:** it waits until it has seen [10] = `04` or [18] = `00`, and then [10] = `03` with [18] = `01`. A Z move is finished when [18] goes `00` → `01`.

---

## 6. Data records

Every record is:
```
<class u8> <op u8> <len u16 LE (whole record, including these 4 bytes)> <body>
```
Classes seen: `02` = galvo / laser, `03` = Z axis, `0a` = control, `00` = terminator.

| Record | Len | Body | Meaning | Sure? |
|---|---|---|---|---|
| `02 41` | 18 | `t u16 · d u16 · x u24 · y u24 · 00 00 00 00` | **Move with the laser off** (jump / preview) | V |
| `02 45` | 18 | same as `02 41` | **Move with the laser on** (mark) | V |
| `02 18` | 30 | `00 01 · period u32 · 00000000 · pulse u32 · 00 x 12` | **Laser settings.** `period` = 48 MHz / frequency (40 kHz = `0x04b0`, 60 kHz = `0x0320`). `pulse` = pulse width in 48 MHz ticks (1 µs = `0x30`, 2 µs = `0x60`) | V |
| `02 10` | 8 | `00 01 00 00` / `00 00 00 00` | **Laser gate** on / off (mark jobs only, never in a preview) | O |
| `02 12` | 6 | `00 01` / `00 00` | Job type: `0001` = **preview**, `0000` = **mark** | O |
| `02 21` | 12 | `ff ff ff ff 01 00 00 00` | Job header, always the same | ? |
| `02 1b` | 12 | 8 zero bytes | Job header, always the same | ? |
| `02 08` | 8 | 4 zero bytes | Job header, always the same | ? |
| `02 1a` | 20 | 16 zero bytes | Job header, always the same | ? |
| `02 05` | 4 | none | End-of-mark marker (before the move back to centre) | O |
| `0a 00` | 8 | `u32` | **Wait / end.** `00000064` (100) after the last mark, `000007d0` (2000) after a Z move, `00000002` = **end of job** | O |
| `03 a0` | 28 | `dir u8 · 00 x 7 · steps u16 · 07 d0 27 10 ff 00 00 19 00 ff 12 c0 14 00` | **Z move** (focus). `dir` (byte 4) `02` = away from the material, `00` = towards it. `steps` at byte 12, **800 steps/mm**. The last 14 bytes never change (speeds / acceleration?) | V |
| `00 00` | 4 | none | Terminator, sent after `0a00 … 0002` in a single packet once a mark finishes | O |

### 6.1 Moves (`02 41` / `02 45`) in detail — V
```
02 45 12 00 | 07 a3 | 00 00 | 00 59 3d | 00 a2 77 | 00 00 00 00
             t=1955  d=0    x=0x593d   y=0xa277
```
- **x, y**: galvo units, **field centre = `0x8000`**. Stored as u24, but all values fit in 16 bits.
- **t**: time for this step in **µs**. This is what sets the speed: t = step length / speed.
- **d**: delay after the step. ComMarker uses 0 inside a line, **80 at a corner**, **100 at the end of a line**, **500 after a jump**, 200 after the final move back to centre.
- ComMarker splits every line into equal steps of **at most 2 mm**, each mapped through the lens.

**mm → galvo units for lens A (70 × 70 mm, the lens fitted)**, fitted to ComMarker's 70 mm square (capture 3) to within 1 unit:
```
u = 0x8000 + 688.8106 · x · (1 + 2.924317e-5 · y²)
v = 0x8000 + 679.6304 · y                  (x, y in mm from the field centre, +x right, +y back)
```
Lens B (150 × 150) is approximately 349.5 / 345.7 units/mm with no bow (captures 1–2).

---

## 7. Sequences

### 7.1 Connect (handshake) — V
```
CMD  01 23 00..                 raw sync              → fa01
CMD  fff1, f0f0
CMD  fffb 0109, 0111, 0110, 0110, 0109, 0101, 0102, 0103, 0104, 0105, 0111, 0106
```
The host never sends a challenge or anything derived from a secret. Connecting is read-only.

### 7.2 Session setup (once after connecting) — V
```
CMD  aa10 0001
CMD  aa34                                  (power-on: state 00 → 01 here)
CMD  aa10 0003
DATA 02 41  t=10000 d=100  → (0x8000, 0x8000)        ← after a power-on: ff f3 first, then the ACK (read twice)
CMD  aa10 0001
CMD  aa2e 01
CMD  aaca 00 00 01 00 ... (setup form)
```

### 7.3 Job start (preview and mark) — V
```
CMD  aac0 0c <ctr> a55a 058205c2 0001        arm
CMD  aaca 00 00 00 00 ... (job form)
CMD  aa10 0001
CMD  aa10 0003
DATA 02 12 <0001 preview | 0000 mark>, 02 21 ffffffff 01000000, 02 1b 0..
CMD  aa24 0000 0000 03e8                     start
DATA [02 10 0001 — mark only]  02 41 t=1 d=100 → centre, 02 08, 02 18 <freq, pulse>, 02 1a,  then the path ...
```

### 7.4 Preview — V
After the job start, the path is sent as `02 41` records only (laser off), looped for the preview time. ComMarker queued about 5 MB with no flow control. Then **stop**:
```
CMD  aa10 0001, aa10 0003
CMD  aac0 0a <ctr> a55a 0380020a 0000
CMD  aac0 0c <ctr> a55a 058205c2 0000        disarm
CMD  aa2c
CMD  aa10 0001                                → state 01
```

### 7.5 Mark — V
```
(job start, with 02 10 0001 laser gate on)
DATA path: 02 41 jump (d=500) to each line, then 02 45 steps (d=80 at corners, 100 at the line end), × passes
DATA 0a00 00000064, 02 05, 02 41 t=5000 d=200 → centre, 02 10 0000 (gate off), 0a00 00000002 (end)
poll aa05 until [10]=04 / [18]=00, then [10]=03 and [18]=01
CMD  aa2c
DATA 0a00 00000002, 00 00
CMD  aa10 0001
CMD  aac0 0a ... 0000, aac0 0c ... 0000      disarm                → state 01
```
**Abort** (Lab Tools; ComMarker's stop does the same): `aa10 0001`, `aa10 0003`, `aac0 0a … 0000`, `aac0 0c … 0000`, `aa2c`.

### 7.6 Focus — V
```
read : aac1 0c <ctr> 01 04 0000 0002 71cb ;  wait ~200 ms ;  aac1 04 <ctr>  → distance
move : aa10 0001, aa10 0003, DATA 03 a0 <dir> .. <steps> .. + 0a00 000007d0, poll [18] 00 → 01, aa10 0001
repeat until within 0.05 mm of 181.000 mm (ComMarker re-measures after every move)
```

---

## 8. Still unknown
- What `aa34`, `aa2e`, the `aaca` values, `aa24`'s `0x3e8`, and the job-header records `0221` / `021b` / `0208` / `021a` mean. We send them exactly as ComMarker does.
- Whether `aa22` really is the lens setting, and what status [29] and [35] mean exactly.
- The 4 KB that `aae*` reads, and the `fffb 0106` blob (licence?). The board marks without any host-side check of them.
- The `aac0` laser-source frames beyond arm/disarm/stop. There is no power command.

@ MC3000 firmware 1.27 patch: per-slot start and stop over USB.
@
@ Stock behaviour: the USB commands 0x05 (start) and 0xFE (stop) act on all slots
@ (they simulate the front-panel "all slots" key). The Bluetooth handler of the same
@ firmware takes a slot bit mask instead. This patch teaches the USB handler the same:
@
@   0F 03 05 <mask> <sum> FF FF     start   bit0 = slot 1 ... bit3 = slot 4
@   0F 03 FE <mask> <sum> FF FF     stop
@
@ mask 0 keeps the stock behaviour (that is what SkyRC's PC program sends); stop with
@ mask 0x0F is also stock "stop all", as over Bluetooth. The per-slot code below is a
@ transcription of the Bluetooth handler's loops (0x08015c48 start, 0x08015cf6 stop).
@
@ It also makes the USB status reply (0x55) say whether the slot holds a cell. The stock
@ reply carries the measured voltage even for an empty slot (about 1 V, floating), where
@ the Bluetooth reply sends 0 V. Byte 28 of the reply, 0 in stock firmware, becomes
@ 1 = slot empty, 2 = cell present (the flag the charger's own screen goes by).
@
@ The code lives in the unused tail of the image's last 1 KB block; two 4-byte
@ instructions in the USB handler (0x080169ea, 0x08016a02) are replaced by jumps to it.

        .syntax unified
        .cpu cortex-m3
        .thumb
        .text
base:                                   @ stands for 0x08004000
        .equ    memclr,        base + 0x0000017a   @ (ptr, len)
        .equ    after_start,   base + 0x00001838   @ called once after the start loop
        .equ    beep,          base + 0x0000e930   @ (tone, 10, 1)
        .equ    load_program,  base + 0x0000f4b4   @ (first slot, last slot)
        .equ    usb_return,    base + 0x000129fe   @ pop {r4-r12, pc}
        .equ    usb_stop_cont, base + 0x000129ee   @ stock stop, after the replaced insn
        .equ    usb_start_cont,base + 0x00012a06   @ stock start, after the replaced insns
        .equ    status_cont,   base + 0x0000f472   @ status reply, the zero fill
        .equ    tone_table,    base + 0x00014a24

        .org    0xf46e                  @ status reply: was  ldrb r0, [r0, #0x11] ; strb r0, [r7, #0x1b]
        b.w     cave_status
        movs    r0, #0x1d               @ was movs r0, #0x1c: start of the zero fill, now after our byte

        .org    0x129ea                 @ USB handler, case 0xFE: was  strb.w r8, [r4, #0x0a]
        b.w     cave_stop
        .org    0x12a02                 @ USB handler, case 0x05: was  ldr r0, =0x20000000 ; movs r1, #0x40
        b.w     cave_start

        .org    0x1594c                 @ first byte after the stock image
@ ---------------------------------------------------------------- start (from 0x08016a02)
cave_start:
        ldr     r0, =0x20001b90         @ received USB frame
        ldrb    r0, [r0, #3]
        ands    r0, r0, #0x0f
        bne     start_masked
        ldr     r0, =0x20000000         @ the two replaced instructions
        movs    r1, #0x40
        b.w     usb_start_cont
start_masked:
        mov     r6, r0                  @ r6 = slot mask
        movs    r5, #0
        movs    r4, #0                  @ r4 = slot
start_loop:
        movs    r0, #1
        lsls    r0, r4
        tst     r0, r6
        beq     start_next
        ldr     r1, =0x20002a98         @ stored program of the slot (34 bytes each)
        add.w   r0, r4, r4, lsl #4
        add.w   r1, r1, r0, lsl #1
        ldrb    r2, [r1]
        cmp     r2, #5
        bne     1f
        ldrb    r2, [r1, #1]
        cmp     r2, #3
        bhi     start_next
1:      ldr     r7, =0x2000121c         @ run state of the slot (38 bytes each)
        add.w   r0, r4, r4, lsl #1
        add.w   r0, r0, r4, lsl #4
        add.w   r7, r7, r0, lsl #1
        ldrb    r0, [r7]
        cmp     r0, #0
        bne     start_next              @ already running
        ldr     r8, =0x200012b4         @ slot record (520 bytes each)
        add.w   r0, r4, r4, lsl #6
        add.w   r8, r8, r0, lsl #3
        ldrb.w  r0, [r8]
        cmp     r0, #0
        beq     start_next              @ no battery
        mov     r0, r4
        mov     r1, r4
        bl      load_program
        movs    r0, #1
        strb    r0, [r7]                @ running
        ldr     r0, =0x2000010b
        strb    r5, [r0, r4]
        ldr     r0, =0x20000103
        strb    r5, [r0, r4]
        strh.w  r5, [r8, #0x1f4]
        ldr     r0, =0x20002480
        rsb.w   r1, r4, r4, lsl #4
        add.w   r0, r0, r1, lsl #3
        movs    r1, #0x78
        bl      memclr
        ldr     r0, =0x20000107
        strb    r5, [r0]
        ldr     r0, =0x200001e3
        strb    r5, [r0]
        ldr     r0, =0x200001e4
        strb    r5, [r0]
        ldr     r0, =0x200001e2
        movs    r1, #2
        strb    r1, [r0]
        ldr     r0, =0x200001f4
        movs    r1, #1
        strb    r1, [r0]
        ldr     r0, =0x2000025c
        strb    r5, [r0, r4]
start_next:
        adds    r4, #1
        cmp     r4, #4
        blo     start_loop
        bl      after_start
        b.w     usb_return

@ ----------------------------------------------------------------- stop (from 0x080169ea)
@ on entry: r4 = 0x20000000, r5 = 0, r8 = 2, r10 = 0x200001e2, r11 = 0x200001e4
cave_stop:
        ldr     r0, =0x20001b90
        ldrb    r0, [r0, #3]
        ands    r0, r0, #0x0f
        beq     stop_all
        cmp     r0, #0x0f
        bne     stop_masked
stop_all:
        strb.w  r8, [r4, #0x0a]         @ the replaced instruction
        b.w     usb_stop_cont
stop_masked:
        mov     r6, r0
        movs    r7, #0
        movs    r4, #0
stop_loop:
        movs    r0, #1
        lsls    r0, r4
        tst     r0, r6
        beq     stop_next
        ldr     r1, =0x2000121c
        add.w   r0, r4, r4, lsl #1
        add.w   r0, r0, r4, lsl #4
        ldrb.w  r2, [r1, r0, lsl #1]
        cmp     r2, #1
        beq     stop_running
        add.w   r0, r4, r4, lsl #6
        ldr     r1, =0x200012b4
        add.w   r0, r1, r0, lsl #3
        adds    r7, #1
        ldrb    r1, [r0, #3]
        cmp     r1, #0
        beq     stop_next
        strb.w  r5, [r11]
        strb    r5, [r0, #3]
        b       stop_next
stop_running:
        strb.w  r5, [r1, r0, lsl #1]    @ not running
        strb.w  r5, [r11]
        ldr     r0, =0x20001ad4         @ settings: beep tone
        ldrb    r0, [r0, #0x10]
        ldr     r1, =0x08018a24
        ldrh.w  r0, [r1, r0, lsl #1]
        movs    r1, #10
        movs    r2, #1
        bl      beep
stop_next:
        adds    r4, #1
        cmp     r4, #4
        blo     stop_loop
        cmp     r7, #4
        bne     2f
        ldr     r1, =0x20000000
        movs    r0, #2
        strb    r0, [r1, #0x0a]
        strb.w  r0, [r10]
        strb.w  r5, [r11]
2:      b.w     usb_return
        .ltorg
@ ---------------------------------------------------------------- status (from 0x0801346e)
@ r7 = reply buffer, r4 = slot record, r2 = 0 and must stay 0
cave_status:
        ldrb    r0, [r0, #0x11]         @ the two replaced instructions
        strb    r0, [r7, #0x1b]
        ldrb    r0, [r4]                @ non-zero when a cell is in the slot
        cbz     r0, 1f
        movs    r0, #1
1:      adds    r0, #1
        strb    r0, [r7, #0x1c]
        b.w     status_cont
cave_end:

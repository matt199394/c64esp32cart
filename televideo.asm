; SPDX-FileCopyrightText: 2026 Matteo <65487240+matt199394@users.noreply.github.com>
; SPDX-License-Identifier: GPL-3.0-or-later
;
; ============================================================================
;  televideo.asm - client C64 per Televideo RAI via cartuccia c64esp32cart
; ----------------------------------------------------------------------------
;  PRG autonomo (BASIC SYS 2061) con interfaccia PETSCII:
;  - menu con elenco pagine;
;  - visualizzazione pagina ricevuta dall'ESP32 (screen+colori a $A000);
;  - navigazione con cursori / tasti numerici.
;
;  Protocollo con l'ESP32 (comando 120):
;    C64 -> ESP32 : 120, page_lo, page_hi (flow control D7 su $DF00)
;    ESP32 -> C64 : blocco a $A000 =
;                   1000 screen codes ($A000) + 1000 color RAM ($A3E8)
;                   + 1 byte bg ($A7D0)
;                   + 4 byte TOD CIA2 ($A7D1-$A7D4, 12h BCD+PM, min, sec, 0)
;                   + 9 byte data ASCII ($A7D5-$A7DD, es. "Ve 18 dic")
;                   (accettati anche blocchi vecchi da 2001/2005 byte)
;  Con il firmware dedicato esp32Televideo l'ESP32 scarica il PNG da RAI,
;  fa l'OCR e invia il blocco; il C64 mostra titolo, data/ora e testo.
;
;  Build reale (per ESP32):
;       acme televideo.asm              -> televideo.prg
;  Build mock per VICE (pagine incorporate, nessun ESP32):
;       acme -DMOCK televideo.asm       -> televideo_mock.prg
; ============================================================================

!ifdef MOCK {
    !to "televideo_mock.prg", cbm
} else {
    !to "televideo.prg", cbm
}

!cpu 6502

getin = $ffe4
ptr1  = $fd
ptr2  = $fb
zsrc  = $f7             ; puntatore sorgente per big title (2 byte)
zdst  = $f5             ; puntatore destinazione per big title (2 byte)

NUM_PAGES = 12

!macro put_str .c, .r, .s, .colr, .rev {
        lda #<.s
        sta $f9
        lda #>.s
        sta $fa
        ldx #.c
        ldy #.r
        lda #.colr
        sta text_color
        lda #.rev
        sta text_rev
        jsr put_text
}

* = $0801
        !word .basic_end
        !word 2026
        !byte $9e
        !text "2061"
        !byte 0
.basic_end
        !word 0
!if * != 2061 {
        !error "l'indirizzo SYS non coincide con il codice"
}

; ---------------------------------------------------------------------------
; Avvio
; ---------------------------------------------------------------------------
start
        sei
        cld
        ldx #$ff
        txs

        lda #$36                ; BASIC spenta: $A000-$BFFF e' RAM
        sta $01
        jsr copy_charset        ; copia charset in RAM a $3800 (per titolo 2x)

        lda #$31                ; IRQ standard KERNAL (serve per GETIN)
        sta $0314
        lda #$ea
        sta $0315

        lda #0
        sta $d01a
        sta $d019

        lda #<nmi_handler       ; NMI per ricevere i blocchi dall'ESP32
        sta $0318
        lda #>nmi_handler
        sta $0319
        cli

        lda $dd00
        and #$fc
        ora #$03                ; VIC bank 0
        sta $dd00
        lda #$1b                ; text mode 25 righe
        sta $d011
        lda #$1e                ; charset (copia) in RAM a $3800, screen $0400
        sta $d018
        lda #$c8                ; 40 colonne
        sta $d016
        lda #1
        sta $cc                 ; cursore KERNAL spento
        lda #14
        sta $d020               ; bordo azzurro chiaro
        lda #0
        sta $d021               ; sfondo nero
        sta menu_idx
        sta input_len
        sta cur_page
        sta cur_page+1
        sta cur_idx
        sta clock_valid

        jsr draw_menu

; ---------------------------------------------------------------------------
; Loop menu principale
; ---------------------------------------------------------------------------
menu_keys
        jsr getin
        beq menu_keys
        cmp #17                 ; CRSR giu'
        beq menu_down
        cmp #145                ; CRSR su
        beq menu_up
        cmp #13                 ; INVIO
        beq menu_enter
        cmp #81                 ; Q
        bne .men_notq
        jmp quit_program
.men_notq
        cmp #113                ; q
        bne .men_skip
        jmp quit_program
.men_skip
        jmp menu_keys

!zone menu_down
menu_down
        ldx menu_idx
        stx tmp_idx
        inx
        cpx #NUM_PAGES
        bcc .ok
        ldx #0
.ok     stx menu_idx
        ldx tmp_idx
        jsr draw_menu_item
        ldx menu_idx
        jsr draw_menu_item
        jmp menu_keys

!zone menu_up
menu_up
        ldx menu_idx
        stx tmp_idx
        dex
        bpl .ok
        ldx #NUM_PAGES-1
.ok     stx menu_idx
        ldx tmp_idx
        jsr draw_menu_item
        ldx menu_idx
        jsr draw_menu_item
        jmp menu_keys

menu_enter
        ldx menu_idx
        lda page_list_lo,x
        sta cur_page
        lda page_list_hi,x
        sta cur_page+1
        stx cur_idx
        lda #0
        sta input_len
        sta cur_sub
        lda #1
        sta sub_count
        jsr tv_request_page
        jmp page_keys

; ---------------------------------------------------------------------------
; Loop visualizzazione pagina
; ---------------------------------------------------------------------------
!zone page_keys
page_keys
        jsr update_clock
        jsr getin
        beq page_keys

        cmp #48                 ; '0'..'9'
        bcc .not_digit
        cmp #58
        bcc .digit

.not_digit
        cmp #17                 ; CRSR giu'
        bne .nd1
        jmp page_next
.nd1    cmp #29                 ; CRSR destra = sottopagina successiva
        bne .nd2
        jmp sub_next
.nd2    cmp #134                ; F3 = sottopagina successiva
        bne .nd3
        jmp sub_next
.nd3    cmp #46                 ; '.' = sottopagina successiva
        bne .nd4
        jmp sub_next
.nd4    cmp #145                ; CRSR su
        bne .nd5
        jmp page_prev
.nd5    cmp #157                ; CRSR sinistra = sottopagina precedente
        bne .nd6
        jmp sub_prev
.nd6    cmp #135                ; F5 = sottopagina precedente
        bne .nd7
        jmp sub_prev
.nd7    cmp #44                 ; ',' = sottopagina precedente
        bne .nd8
        jmp sub_prev
.nd8
        cmp #133                ; F1 = menu
        bne .nd9
        jmp to_menu
.nd9    cmp #82                 ; R = ricarica
        bne .nd10
        jmp page_reload
.nd10   cmp #114                ; r
        bne .nd11
        jmp page_reload
.nd11   cmp #81                 ; Q
        bne .pg_notq
        jmp quit_program
.pg_notq
        cmp #113                ; q
        bne .pg_notq2
        jmp quit_program
.pg_notq2
        cmp #20                 ; DELETE
        bne .pg_notdel
        jmp input_delete
.pg_notdel
        cmp #13                 ; INVIO
        bne .pg_noenter
        jmp input_enter
.pg_noenter
        jmp page_keys

.digit
        jmp input_digit

page_next
        jsr page_step_next
        lda #0
        sta cur_sub
        lda #1
        sta sub_count
        jmp page_request

page_prev
        jsr page_step_prev
        lda #0
        sta cur_sub
        lda #1
        sta sub_count
        jmp page_request

sub_next
        lda sub_count
        cmp #2
        bcs sub_next_ok
        jmp page_keys
sub_next_ok
        inc cur_sub
        lda cur_sub
        cmp sub_count
        bcc sub_next_go
        lda #0
        sta cur_sub
sub_next_go
        jmp page_request

sub_prev
        lda sub_count
        cmp #2
        bcs sub_prev_ok
        jmp page_keys
sub_prev_ok
        lda cur_sub
        bne sub_prev_dec
        lda sub_count
        sec
        sbc #1
        sta cur_sub
        jmp page_request
sub_prev_dec
        dec cur_sub
        jmp page_request

page_reload
        lda #0
        sta input_len
        jmp page_request

page_request
        jsr tv_request_page
        jmp page_keys

to_menu
        lda cur_idx
        cmp #255
        bne .ok
        lda #0
.ok     sta menu_idx
        jsr draw_menu
        jmp menu_keys

quit_program
        lda #0
        sta $cc
        jmp $fce2               ; reset C64 (torna a BASIC)

; ---------------------------------------------------------------------------
; Input numero pagina (max 3 cifre)
; ---------------------------------------------------------------------------
input_digit
        ldx input_len
        cpx #3
        bcs .full
        sta input_buf,x
        inx
        stx input_len
        jsr show_input_status
        jmp page_keys
.full
        jmp page_keys

!zone input_delete
input_delete
        lda input_len
        bne .notzero
        jmp page_keys
.notzero
        dec input_len
        lda input_len
        bne .update
        jsr draw_page_overlay
        jmp page_keys
.update
        jsr show_input_status
        jmp page_keys

!zone input_enter
input_enter
        lda input_len
        bne .parse
        ; nessuna cifra: ricarica pagina corrente
        jmp page_reload
.parse
        lda #0
        sta new_page
        sta new_page+1
        ldy #0
.loop
        ; calcola new_page * 10 = *2 + *8 (valori <= 999)
        lda new_page
        sta fmt_lo
        lda new_page+1
        sta fmt_hi
        ; *2 in new_page
        lda fmt_lo
        asl
        sta new_page
        lda fmt_hi
        rol
        sta new_page+1
        ; *8 in A/fmt_hi a partire dall'originale
        lda fmt_lo
        asl
        rol fmt_hi
        asl
        rol fmt_hi
        asl
        rol fmt_hi
        clc
        adc new_page
        sta new_page
        lda fmt_hi
        adc new_page+1
        sta new_page+1
        ; aggiungi la cifra
        lda input_buf,y
        sec
        sbc #48
        clc
        adc new_page
        sta new_page
        lda new_page+1
        adc #0
        sta new_page+1
        iny
        cpy input_len
        bne .loop

        ; valida 1..999
        lda new_page+1
        cmp #3
        bcc .maybe_ok
        bne .invalid
        lda new_page
        cmp #232
        bcs .invalid
.maybe_ok
        lda new_page
        ora new_page+1
        beq .invalid
        lda new_page
        sta cur_page
        lda new_page+1
        sta cur_page+1
        lda #0
        sta input_len
        sta cur_sub
        lda #1
        sta sub_count
        jsr find_page_index
        jmp page_request
.invalid
        lda #0
        sta input_len
        jsr draw_page_overlay
        jmp page_keys

; ---------------------------------------------------------------------------
; Utility pagine
; ---------------------------------------------------------------------------
!zone page_step_next
page_step_next
        jsr find_page_index
        lda cur_idx
        cmp #255
        bne .inlist
        ; pagina fuori elenco: vai alla prima successiva o wrappa
        jsr find_next_list_page
        jmp .setpage
.inlist
        clc
        adc #1
        cmp #NUM_PAGES
        bcc .inrange
        lda #0
.inrange
        tax
        lda page_list_lo,x
        sta cur_page
        lda page_list_hi,x
        sta cur_page+1
        stx cur_idx
        rts
.setpage
        lda new_list_idx
        tax
        lda page_list_lo,x
        sta cur_page
        lda page_list_hi,x
        sta cur_page+1
        stx cur_idx
        rts

!zone page_step_prev
page_step_prev
        jsr find_page_index
        lda cur_idx
        cmp #255
        bne .inlist
        jsr find_prev_list_page
        jmp .setpage
.inlist
        tay
        dey
        bpl .ok
        ldy #NUM_PAGES-1
.ok     tya
        tax
        lda page_list_lo,x
        sta cur_page
        lda page_list_hi,x
        sta cur_page+1
        stx cur_idx
        rts
.setpage
        lda new_list_idx
        tax
        lda page_list_lo,x
        sta cur_page
        lda page_list_hi,x
        sta cur_page+1
        stx cur_idx
        rts

!zone find_page_index
find_page_index
        ldx #0
.loop
        lda page_list_lo,x
        cmp cur_page
        bne .next
        lda page_list_hi,x
        cmp cur_page+1
        beq .found
.next
        inx
        cpx #NUM_PAGES
        bne .loop
        lda #255
        sta cur_idx
        rts
.found
        stx cur_idx
        rts

; prima pagina dell'elenco >= cur_page (o 0)
!zone find_next_list_page
find_next_list_page
        ldx #0
.loop
        lda page_list_hi,x
        cmp cur_page+1
        bcc .next
        bne .found
        lda page_list_lo,x
        cmp cur_page
        bcs .found
.next
        inx
        cpx #NUM_PAGES
        bne .loop
        ldx #0
.found
        stx new_list_idx
        rts

; ultima pagina dell'elenco <= cur_page (o ultima)
!zone find_prev_list_page
find_prev_list_page
        ldx #NUM_PAGES-1
.loop
        lda page_list_hi,x
        cmp cur_page+1
        bcc .found
        bne .next
        lda page_list_lo,x
        cmp cur_page
        beq .found
        bcc .found
.next
        dex
        bpl .loop
        ldx #NUM_PAGES-1
.found
        stx new_list_idx
        rts

; ---------------------------------------------------------------------------
; Richiesta pagina all'ESP32 (o mock in VICE)
; ---------------------------------------------------------------------------
!ifdef MOCK {
!zone tv_request_page
tv_request_page
        jsr show_loading
        ; mock: sottopagine come sulla RAI (100 -> 11, 102 -> 3)
        lda #1
        sta sub_count
        lda cur_page
        bne .sub_chk
        lda cur_page+1
.sub_chk
        cmp #100
        bne .chk102
        lda #11
        sta sub_count
        jmp .sub_ok
.chk102 lda cur_page
        cmp #102
        bne .sub_ok
        lda #3
        sta sub_count
.sub_ok
        lda cur_sub
        cmp sub_count
        bcc .sub_idx_ok
        lda #0
        sta cur_sub
.sub_idx_ok
        jsr find_page_index
        lda cur_idx
        cmp #255
        beq .notfound
        ldy cur_idx
        lda mock_bg,y
        sta $d021
        lda mock_screen_lo,y
        sta $f9
        lda mock_screen_hi,y
        sta $fa
        lda #$00
        sta ptr2
        lda #$04
        sta ptr2+1
        jsr copy1000
        ldy cur_idx
        lda mock_color_lo,y
        sta $f9
        lda mock_color_hi,y
        sta $fa
        lda #$00
        sta ptr2
        lda #$d8
        sta ptr2+1
        jsr copy1000
        jsr set_text_vic
        jsr mock_set_clock
        jsr draw_big_title
        jsr draw_date
        jsr update_clock
        jsr draw_page_overlay
        rts
.notfound
        jsr show_local_error
        rts

; In MOCK (VICE) simula un orario fisso per data/ora e TOD CIA2.
mock_set_clock
        ldx #0
.dloop
        lda mock_date_str,x
        jsr conv_char_to_screen
        sta date_buf,x
        inx
        cpx #9
        bne .dloop
        lda #1
        sta date_valid
        lda $dd0e
        ora #$80                ; TOD 50 Hz
        sta $dd0e
        lda $dd0f
        and #$7f
        sta $dd0f
        lda #$91                ; 11:08:59 PM -> 23:08:59
        sta $dd0b
        lda #$08
        sta $dd0a
        lda #$59
        sta $dd09
        lda #0
        sta $dd08
        lda #1
        sta clock_valid
        lda #$ff
        sta clock_hm
        sta clock_hm+1
        sta clock_sec_last
        rts
mock_date_str !text "Ve 18 dic",0
} else {
!zone tv_request_page
tv_request_page
        jsr show_loading
        lda #0
        sta RXFULL
        sta RYINDEX
        lda #1
        sta rxState
        lda #120
        sta $de00
        jsr wait_ready
        bcs .fail
        lda cur_page
        sta $de00
        jsr wait_ready
        bcs .fail
        lda cur_page+1
        sta $de00
        jsr wait_ready
        bcs .fail
        lda cur_sub
        sta $de00
        jsr wait_rx_long
        lda RXFULL
        beq .fail
        lda SIZE+3
        cmp #$a0
        bne .fail
        lda SIZE+2
        bne .fail
        lda SIZE+1
        cmp #$07                ; 2001 = $07D1, 2005 = $07D5 (con ora)
        bne .fail
        lda SIZE
        cmp #$d1                ; 2001: senza orario
        beq .len_ok
        cmp #$d5                ; 2005: +4 byte ora per CIA2 TOD
        beq .len_ok
        cmp #$de                ; 2014: +9 byte data "Ve 18 dic"
        beq .len_ok
        cmp #$e4                ; 2020: +sub,count,flags (sottopagine)
        bne .fail
.len_ok
        jsr show_tv_template
        rts
.fail
        lda #0
        sta rxState
        jsr show_local_error
        rts
}

show_tv_template
        lda #$00
        sta $f9
        lda #$a0
        sta $fa
        lda #$00
        sta ptr2
        lda #$04
        sta ptr2+1
        jsr copy1000
        lda #<$a3e8
        sta $f9
        lda #>$a3e8
        sta $fa
        lda #$00
        sta ptr2
        lda #$d8
        sta ptr2+1
        jsr copy1000
        lda $a7d0
        sta $d021
        lda SIZE
        cmp #$e4
        beq .newfmt
        ; --- formati vecchi: niente sottopagine ---
        lda #0
        sta cur_sub
        lda #1
        sta sub_count
        lda SIZE
        cmp #$d1
        bne .not_d1
        lda #0
        sta date_valid
        sta clock_valid
        jmp .draw
.not_d1
        cmp #$d5
        beq .tod_only
        cmp #$de
        bne .draw
        jsr copy_date
.tod_only
        jsr set_cia_tod
        jmp .draw
.newfmt
        lda $a7de               ; indice sottopagina corrente (0..count-1)
        sta cur_sub
        lda $a7df               ; numero sottopagine della pagina
        bne .have_count
        lda #1
.have_count
        sta sub_count
        lda #0
        sta date_valid
        sta clock_valid
        lda $a7e0               ; flags: bit0=ora, bit1=data
        pha
        and #$01
        beq .new_noclock
        jsr set_cia_tod
.new_noclock
        pla
        and #$02
        beq .draw
        jsr copy_date
.draw
        jsr set_text_vic
        jsr draw_page_overlay
        jsr draw_big_title
        jsr draw_date
        jsr update_clock
        rts

; ---------------------------------------------------------------------------
; Charset in RAM ($3800): copia della metà lowercase della ROM ($D800-$DFFF)
; ---------------------------------------------------------------------------
!zone copy_charset
copy_charset
        php
        sei
        lda $01
        pha
        and #$fb                ; CHAREN=0: char ROM visibile a $D000-$DFFF
        sta $01
        lda #$00
        sta ptr1
        sta ptr2
        lda #$d8
        sta ptr1+1
        lda #$38
        sta ptr2+1
        ldx #8
        ldy #0
.page
        lda (ptr1),y
        sta (ptr2),y
        iny
        bne .page
        inc ptr1+1
        inc ptr2+1
        dex
        bne .page
        pla
        sta $01
        plp
        rts

; ---------------------------------------------------------------------------
; Data: $A7D5..$A7DD = 9 char ASCII "Ve 18 dic"
; ---------------------------------------------------------------------------
!zone copy_date
copy_date
        ldx #0
.loop
        lda $a7d5,x
        jsr conv_char_to_screen
        sta date_buf,x
        inx
        cpx #9
        bne .loop
        lda #1
        sta date_valid
        rts

; ---------------------------------------------------------------------------
; Ora: sincronizza CIA2 TOD ($DD08-$DD0B) e mostra data+ora in riga 0
; ---------------------------------------------------------------------------
!zone set_cia_tod
; $A7D1..$A7D4 = ore BCD 12h + bit7 PM, minuti BCD, secondi BCD, decimi (0)
set_cia_tod
        lda $dd0e
        ora #$80                ; CRA bit7: TOD 50 Hz (PAL)
        sta $dd0e
        lda $dd0f
        and #$7f                ; CRB bit7=0: scritture su TOD, non alarm
        sta $dd0f
        lda $a7d1
        sta $dd0b               ; ore (ferma il TOD)
        lda $a7d2
        sta $dd0a
        lda $a7d3
        sta $dd09
        lda $a7d4
        sta $dd08               ; decimi: riavvia il TOD
        lda #1
        sta clock_valid
        lda #$ff
        sta clock_hm
        sta clock_hm+1
        sta clock_sec_last      ; forza il ridisegno
        rts

!zone draw_date
; Data "Ve 18 dic" (screen code) in riga 0, colonne 21..29
draw_date
        lda date_valid
        beq .none
        ldx #0
.loop
        lda date_buf,x
        sta $0415,x
        lda #1                  ; bianco
        sta $d815,x
        inx
        cpx #9
        bne .loop
        lda #32
        sta $041e               ; spazio separatore colonna 30
        lda #1
        sta $d81e
.none
        rts

!zone redraw_time
; "HH:MM:SS" in riga 0, colonne 31..38; i ':' lampeggiano col bit0 dei secondi
redraw_time
        lda clk_hr
        lsr
        lsr
        lsr
        lsr
        ora #$30
        sta $041f
        lda clk_hr
        and #$0f
        ora #$30
        sta $0420
        lda clk_sec
        and #$01
        beq .c1off
        lda #$3a
        sta $0421
        jmp .c1done
.c1off
        lda #32
        sta $0421
.c1done
        lda clk_min
        lsr
        lsr
        lsr
        lsr
        ora #$30
        sta $0422
        lda clk_min
        and #$0f
        ora #$30
        sta $0423
        lda clk_sec
        and #$01
        beq .c2off
        lda #$3a
        sta $0424
        jmp .c2done
.c2off
        lda #32
        sta $0424
.c2done
        lda clk_sec
        lsr
        lsr
        lsr
        lsr
        ora #$30
        sta $0425
        lda clk_sec
        and #$0f
        ora #$30
        sta $0426
        ldx #0
.clr
        lda #7                  ; giallo
        sta $d81f,x
        inx
        cpx #8
        bne .clr
        rts

!zone update_clock
; Legge il TOD di CIA2, converte 12h+PM in 24h BCD e aggiorna l'ora.
update_clock
        lda clock_valid
        beq .out
        lda $dd0b
        sta clk_raw
        lda $dd0a
        sta clk_min
        lda $dd09
        sta clk_sec
        lda $dd08               ; unlatch
        lda clk_raw
        and #$1f
        sta clk_hr
        lda clk_raw
        bpl .am
        lda clk_hr
        cmp #$12                ; 12 PM resta 12
        beq .conv_done
        php
        sei
        sed
        clc
        adc #$12                ; 1..11 PM -> 13..23
        cld
        plp
        sta clk_hr
        jmp .conv_done
.am
        lda clk_hr
        cmp #$12                ; 12 AM -> 00
        bne .conv_done
        lda #0
        sta clk_hr
.conv_done
        lda clock_hm
        cmp clk_hr
        bne .redraw
        lda clock_hm+1
        cmp clk_min
        bne .redraw
        lda clock_sec_last
        cmp clk_sec
        beq .out
.redraw
        lda clk_hr
        sta clock_hm
        lda clk_min
        sta clock_hm+1
        lda clk_sec
        sta clock_sec_last
        jsr redraw_time
.out
        rts

; ---------------------------------------------------------------------------
; Titolo grande: righe 1-2, lettere 16x16 generate dal charset 8x8 (x2)
; ---------------------------------------------------------------------------
!zone draw_big_title
draw_big_title
        ; pulisce righe 1 e 2
        lda #32
        sta fill_code
        lda #0
        sta fill_color
        ldx #1
        jsr fill_row
        ldx #2
        jsr fill_row

        jsr find_page_index
        lda cur_idx
        cmp #255
        beq .none
        tax
        lda title_lo,x
        sta $f9
        lda title_hi,x
        sta $fa
        jmp draw_big_title_str
.none
        rts

!zone draw_big_title_str
; $f9/$fa = stringa titolo (ASCII maiuscolo, terminata da 0)
draw_big_title_str
        ldy #0
.lenloop
        lda ($f9),y
        beq .lendone
        iny
        bne .lenloop
.lendone
        sty big_len
        tya
        bne .have_len
        jmp .done
.have_len
        asl                     ; width = len*2
        sta tmp_lo
        lda #40
        sec
        sbc tmp_lo
        lsr
        sta big_startcol
        lda #0
        sta big_ucount
        sta big_pos
.posloop
        ldy big_pos
        lda ($f9),y
        bne .have_char
        jmp .done
.have_char
        sta big_char
        cmp #32
        beq .nextpos
        ldx #0
.search
        cpx big_ucount
        beq .newchar
        lda big_uniq,x
        cmp big_char
        beq .foundchar
        inx
        bne .search
.newchar
        lda big_ucount
        cmp #10
        bcs .nextpos            ; max 10 lettere uniche (40 tile)
        lda big_char
        ldx big_ucount
        sta big_uniq,x
        stx big_uidx
        inc big_ucount
        jsr gen_big_tiles
        jmp .drawchar
.foundchar
        stx big_uidx
.drawchar
        lda big_uidx
        asl
        asl
        sta big_slot
        lda big_pos
        asl
        clc
        adc big_startcol
        sta big_col
        lda #0
        sta big_quad
.cellloop
        lda big_slot
        clc
        adc big_quad
        tax
        lda tile_codes,x
        sta tmp_code
        lda #7                  ; giallo
        sta tmp_color
        lda big_quad
        and #1
        clc
        adc big_col
        tax                     ; X = colonna
        lda big_quad
        lsr
        clc
        adc #1
        tay                     ; Y = riga (1 o 2)
        jsr draw_cell_xy
        inc big_quad
        lda big_quad
        cmp #4
        bne .cellloop
.nextpos
        inc big_pos
        lda big_pos
        cmp big_len
        bcs .done
        jmp .posloop
.done
        rts

!zone gen_big_tiles
; Genera i 4 tile 8x8 (16x16 in 2x2 celle) del carattere big_char
; nello slot big_uidx (codici screen da tile_codes).
gen_big_tiles
        ; zsrc = $3800 + big_char*8
        lda #0
        sta tmp_hi
        lda big_char
        asl
        rol tmp_hi
        asl
        rol tmp_hi
        asl
        rol tmp_hi
        sta zsrc
        lda tmp_hi
        clc
        adc #$38
        sta zsrc+1
        lda #0
        sta big_quad
.qloop
        lda big_uidx
        asl
        asl
        clc
        adc big_quad
        tax
        lda tile_codes,x
        sta tmp_code
        ; zdst = $3800 + code*8
        lda #0
        sta tmp_hi
        lda tmp_code
        asl
        rol tmp_hi
        asl
        rol tmp_hi
        asl
        rol tmp_hi
        sta zdst
        lda tmp_hi
        clc
        adc #$38
        sta zdst+1
        lda #0
        sta big_row
.rloop
        ; src index = row/2 + (quad&2 ? 4 : 0)
        lda big_row
        lsr
        sta tmp_lo
        lda big_quad
        and #2
        beq .no4
        lda tmp_lo
        clc
        adc #4
        sta tmp_lo
.no4
        ldy tmp_lo
        lda (zsrc),y
        sta big_srcbyte
        lda big_quad
        and #1
        bne .low
        lda big_srcbyte
        lsr
        lsr
        lsr
        lsr
        jmp .expand
.low
        lda big_srcbyte
        and #$0f
.expand
        tax
        lda nibble_expand,x
        ldy big_row
        sta (zdst),y
        inc big_row
        lda big_row
        cmp #8
        bne .rloop
        inc big_quad
        lda big_quad
        cmp #4
        beq .qdone
        jmp .qloop
.qdone
        rts

set_text_vic
        lda #$1b
        sta $d011
        lda #$1e
        sta $d018
        lda #$c8
        sta $d016
        lda #1
        sta $cc
        lda #14
        sta $d020
        rts

; ---------------------------------------------------------------------------
; Disegno interfaccia
; ---------------------------------------------------------------------------
!zone draw_menu
draw_menu
        lda #0
        sta $d021
        lda #14
        sta $d020
        jsr set_text_vic
        jsr clear_screen_text
        jsr draw_frame
        +put_str 13,2,str_title,7,0
        +put_str 9,3,str_subtitle,3,0

        ldx #0
.items
        txa
        pha
        jsr draw_menu_item
        pla
        tax
        inx
        cpx #NUM_PAGES
        bne .items

        +put_str 4,20,str_menu_help1,1,0
        +put_str 6,21,str_menu_help2,3,0
        +put_str 16,22,str_menu_help3,2,0
        rts

; X = indice voce (0..NUM_PAGES-1)
!zone draw_menu_item
draw_menu_item
        stx tmp_idx
        txa
        clc
        adc #6
        sta tmp_row             ; riga 6..17

        lda menu_idx
        cmp tmp_idx
        bne .normal
        ; voce selezionata: barra ciano con testo nero (reverse video)
        lda #160
        sta fill_code
        lda #3
        sta fill_color
        ldx tmp_row
        jsr fill_row
        lda #1
        sta text_rev
        lda #3
        sta text_color
        jmp .borders
.normal
        lda #32
        sta fill_code
        lda #0
        sta fill_color
        ldx tmp_row
        jsr fill_row
        lda #0
        sta text_rev
        lda #1
        sta text_color
.borders
        lda #93
        sta tmp_code
        lda #14
        sta tmp_color
        ldx #0
        ldy tmp_row
        jsr draw_cell_xy
        ldx #39
        ldy tmp_row
        jsr draw_cell_xy

        ; stringa voce
        ldx tmp_idx
        lda menu_line_lo,x
        sta $f9
        lda menu_line_hi,x
        sta $fa
        ldx #6
        ldy tmp_row
        jsr put_text
        rts

!zone draw_frame
draw_frame
        lda #64
        sta fill_code
        lda #14
        sta fill_color
        ldx #0
        jsr fill_row
        ldx #24
        jsr fill_row

        lda #14
        sta tmp_color
        lda #1
        sta tmp_idx
.vloop
        lda #93
        sta tmp_code
        lda #14
        sta tmp_color
        ldx #0
        ldy tmp_idx
        jsr draw_cell_xy
        ldx #39
        ldy tmp_idx
        jsr draw_cell_xy
        inc tmp_idx
        lda tmp_idx
        cmp #24
        bne .vloop

        lda #43
        sta tmp_code
        lda #14
        sta tmp_color
        ldx #0
        ldy #0
        jsr draw_cell_xy
        ldx #39
        ldy #0
        jsr draw_cell_xy
        ldx #0
        ldy #24
        jsr draw_cell_xy
        ldx #39
        ldy #24
        jsr draw_cell_xy
        rts

!zone draw_page_overlay
draw_page_overlay
        jsr format_page
        ; indice pagina (se presente nell'elenco)
        lda cur_idx
        cmp #255
        bne .idx_ok
        lda #'?'
        sta idx_digits
        sta idx_digits+1
        lda #0
        sta idx_digits+2
        jmp .idx_done
.idx_ok
        lda cur_idx
        clc
        adc #1
        lda #<idx_digits
        sta $f9
        lda #>idx_digits
        sta $fa
        lda cur_idx
        clc
        adc #1
        jsr format_u8
.idx_done
        lda #<tot_digits
        sta $f9
        lda #>tot_digits
        sta $fa
        lda #NUM_PAGES
        jsr format_u8

        ; barra superiore nera per la riga help (riga 23)
        lda #160
        sta fill_code
        lda #0
        sta fill_color
        ldx #23
        jsr fill_row
        ; barra status azzurra (riga 24)
        lda #160
        sta fill_code
        lda #14
        sta fill_color
        ldx #24
        jsr fill_row

        +put_str 1,23,str_page_help,3,0

        +put_str 1,24,str_status_pag,14,1
        lda #<page_digits
        sta $f9
        lda #>page_digits
        sta $fa
        lda #3
        ldx #5
        ldy #24
        jsr put_bar_bytes

        +put_str 9,24,str_status_lb,14,1

        lda #<idx_digits
        sta $f9
        lda #>idx_digits
        sta $fa
        lda #2
        ldx #10
        ldy #24
        jsr put_bar_bytes

        +put_str 12,24,str_status_slash,14,1

        lda #<tot_digits
        sta $f9
        lda #>tot_digits
        sta $fa
        lda #2
        ldx #13
        ldy #24
        jsr put_bar_bytes

        +put_str 15,24,str_status_tail,14,1
        jsr draw_sub_indicator
        rts

; Indicatore sottopagina in riga 0 (es. "1/3"), dopo "PAGINA nnn".
; Compare solo se la pagina ha piu' di una sottopagina.
!zone draw_sub_indicator
draw_sub_indicator
        lda sub_count
        cmp #2
        bcs .show
        rts
.show
        lda #<sub_str
        sta $f9
        lda #>sub_str
        sta $fa
        lda cur_sub
        clc
        adc #1
        jsr format_u8_trim       ; X = lunghezza, sub_str = "n" + NUL
        lda #'/'
        sta sub_str,x
        inx
        stx tmp_col
        lda #<sub_str
        clc
        adc tmp_col
        sta $f9
        lda #>sub_str
        adc #0
        sta $fa
        lda sub_count
        jsr format_u8_trim       ; appende "m" + NUL
        lda #<sub_str
        sta $f9
        lda #>sub_str
        sta $fa
        lda #1                  ; bianco
        sta text_color
        lda #0
        sta text_rev
        ldx #12                 ; colonna 12, riga 0
        ldy #0
        jmp put_text

show_loading
        lda #160
        sta fill_code
        lda #14
        sta fill_color
        ldx #24
        jsr fill_row
        +put_str 1,24,str_loading,14,1
        jsr format_page
        lda #<page_digits
        sta $f9
        lda #>page_digits
        sta $fa
        lda #3
        ldx #20
        ldy #24
        jsr put_bar_bytes
        rts

!zone show_input_status
show_input_status
        lda #160
        sta fill_code
        lda #14
        sta fill_color
        ldx #24
        jsr fill_row
        +put_str 1,24,str_input_prefix,14,1
        ; copia cifre + underscore in input_display
        ldx #0
.copy
        cpx input_len
        beq .under
        lda input_buf,x
        sta input_display,x
        inx
        bne .copy
.under
        lda #'_'
        sta input_display,x
        inx
        lda #0
        sta input_display,x
        lda #<input_display
        sta $f9
        lda #>input_display
        sta $fa
        txa
        sta tmp_len
        ldx #9
        ldy #24
        lda tmp_len
        jsr put_bar_bytes
        rts

show_local_error
        jsr clear_screen_text
        lda #0
        sta $d021
        jsr set_text_vic
        jsr draw_frame
        +put_str 13,2,str_title,7,0
        +put_str 9,5,str_err1,2,0
        +put_str 7,6,str_err2,1,0
        +put_str 8,8,str_err3,3,0
        jsr draw_page_overlay
        rts

; ---------------------------------------------------------------------------
; Righe e celle schermo
; ---------------------------------------------------------------------------
; X=riga, fill_code/fill_color
!zone fill_row
fill_row
        lda row_off_lo,x
        sta ptr2
        lda row_off_hi,x
        clc
        adc #$04
        sta ptr2+1
        lda ptr2
        sta ptr1
        lda ptr2+1
        clc
        adc #$d4
        sta ptr1+1
        ldy #0
.loop
        lda fill_code
        sta (ptr2),y
        lda fill_color
        sta (ptr1),y
        iny
        cpy #40
        bne .loop
        rts

; X=col, Y=row, tmp_code, tmp_color
draw_cell_xy
        stx tmp_col
        sty tmp_row
        lda row_off_lo,y
        clc
        adc tmp_col
        sta ptr2
        lda row_off_hi,y
        adc #$04
        sta ptr2+1
        lda ptr2
        sta ptr1
        lda ptr2+1
        clc
        adc #$d4
        sta ptr1+1
        ldy #0
        lda tmp_code
        sta (ptr2),y
        lda tmp_color
        sta (ptr1),y
        rts

; Testo: X=col, Y=row, $f9/$fa=stringa, text_color, text_rev
!zone put_text
put_text
        stx tmp_col
        sty tmp_row
        lda row_off_lo,y
        clc
        adc tmp_col
        sta ptr2
        lda row_off_hi,y
        adc #$04
        sta ptr2+1
        lda ptr2
        sta ptr1
        lda ptr2+1
        clc
        adc #$d4
        sta ptr1+1
        ldy #0
.loop
        lda ($f9),y
        beq .done
        jsr conv_char_to_screen
        ldx text_rev
        beq .norev
        ora #$80
.norev
        sta (ptr2),y
        lda text_color
        sta (ptr1),y
        iny
        cpy #40
        bcc .loop
.done
        rts

; Byte in barra reverse: X=col, Y=row, $f9/$fa=bytes, A=len (colore 14)
!zone put_bar_bytes
put_bar_bytes
        sta tmp_len
        stx tmp_col
        sty tmp_row
        lda row_off_lo,y
        clc
        adc tmp_col
        sta ptr2
        lda row_off_hi,y
        adc #$04
        sta ptr2+1
        lda ptr2
        sta ptr1
        lda ptr2+1
        clc
        adc #$d4
        sta ptr1+1
        ldy #0
.loop
        cpy tmp_len
        beq .done
        lda ($f9),y
        jsr conv_char_to_screen
        ora #$80
        sta (ptr2),y
        lda #14
        sta (ptr1),y
        iny
        bne .loop
.done
        rts

; A=carattere ASCII/PET -> A=codice screen (charset minuscolo)
conv_char_to_screen
        cmp #64
        bcc .direct
        beq .at
        cmp #91
        bcc .direct
        beq .lbracket
        cmp #93
        beq .rbracket
        cmp #97
        bcc .space
        cmp #123
        bcc .lower
.space
        lda #32
        rts
.at
        lda #0
        rts
.lbracket
        lda #27
        rts
.rbracket
        lda #29
        rts
.lower
        sec
        sbc #96
        rts
.direct
        rts

clear_screen_text
        ldy #0
        lda #32
.l1
        sta $0400,y
        sta $0500,y
        sta $0600,y
        iny
        bne .l1
        ldy #0
        lda #32
.l2
        sta $0700,y
        iny
        cpy #232
        bne .l2
        ldy #0
        lda #1
.c1
        sta $d800,y
        sta $d900,y
        sta $da00,y
        iny
        bne .c1
        ldy #0
        lda #1
.c2
        sta $db00,y
        iny
        cpy #232
        bne .c2
        rts

; Copia 1000 byte da ($f9) a ($fb/$fc=ptr2)
copy1000
        ldy #0
        ldx #3
.block
        lda ($f9),y
        sta (ptr2),y
        iny
        bne .block
        inc $fa
        inc ptr2+1
        dex
        bne .block
        ldy #0
.tail
        lda ($f9),y
        sta (ptr2),y
        iny
        cpy #232
        bne .tail
        rts

; ---------------------------------------------------------------------------
; Formattazione numeri
; ---------------------------------------------------------------------------
!zone format_page
format_page
        lda cur_page
        sta fmt_lo
        lda cur_page+1
        sta fmt_hi
        ldy #0
.hloop
        lda fmt_hi
        bne .hsub
        lda fmt_lo
        cmp #100
        bcc .hdone
.hsub
        lda fmt_lo
        sec
        sbc #100
        sta fmt_lo
        lda fmt_hi
        sbc #0
        sta fmt_hi
        iny
        jmp .hloop
.hdone
        tya
        clc
        adc #48
        sta page_digits
        ldy #0
.tloop
        lda fmt_lo
        cmp #10
        bcc .tdone
        sec
        sbc #10
        sta fmt_lo
        iny
        jmp .tloop
.tdone
        tya
        clc
        adc #48
        sta page_digits+1
        lda fmt_lo
        clc
        adc #48
        sta page_digits+2
        lda #0
        sta page_digits+3
        rts

; A = valore (0..99) -> stringa decimale senza zero iniziale in ($f9),
; terminata da NUL; ritorna X = lunghezza (1 o 2).
!zone format_u8_trim
format_u8_trim
        sta tmp_rem
        ldy #0
        ldx #0
        lda #0
        sta tmp_digit
.ten
        lda tmp_rem
        cmp #10
        bcc .under10
        sec
        sbc #10
        sta tmp_rem
        inc tmp_digit
        jmp .ten
.under10
        lda tmp_digit
        beq .units
        clc
        adc #48
        sta ($f9),y
        iny
        inx
.units
        lda tmp_rem
        clc
        adc #48
        sta ($f9),y
        iny
        inx
        lda #0
        sta ($f9),y
        rts

; A = valore (0..99), $f9/$fa = destinazione (3 byte)
!zone format_u8
format_u8
        ldy #0
.loop
        cmp #10
        bcc .done
        sec
        sbc #10
        iny
        jmp .loop
.done
        sta tmp_rem
        tya
        clc
        adc #48
        ldy #0
        sta ($f9),y
        lda tmp_rem
        clc
        adc #48
        iny
        sta ($f9),y
        lda #0
        iny
        sta ($f9),y
        rts

; ---------------------------------------------------------------------------
; Ricezione blocchi dall'ESP32 via NMI + flow control
; ---------------------------------------------------------------------------
!zone wait_ready
wait_ready
        lda $a2
        sta wait_t0
.w
        lda $df00
        cmp #128
        bcs .ok
        lda $a2
        sec
        sbc wait_t0
        cmp #120                ; ~2 s
        bcc .w
        sec
        rts
.ok
        clc
        rts

!zone wait_rx_long
wait_rx_long
        lda $a2
        sta wait_t0
        lda #0
        sta wait_wrap
.loop
        lda rxState
        beq .ok
        lda $a2
        cmp wait_t0
        bcs .nowrap
        inc wait_wrap
        lda wait_wrap
        cmp #8                  ; ~34 s
        bcs .timeout
.nowrap
        lda $a2
        sta wait_t0
        jmp .loop
.timeout
        lda #0
        sta rxState
.ok
        rts

!zone nmi_handler
nmi_handler
        bit $dd0d
        php
        pha
        txa
        pha
        tya
        pha
        lda rxState
        cmp #2
        bne .notdata
        ldy RYINDEX
        ldx ptr2+1
        beq .rem
        lda $df00
        sta (ptr1),y
        iny
        bne .savey
        inc ptr1+1
        dex
        stx ptr2+1
        bne .savey
        lda ptr2
        bne .savey
        jmp .complete
.savey
        sty RYINDEX
        jmp .exit
.rem
        ldx ptr2
        beq .complete
        lda $df00
        sta (ptr1),y
        iny
        sty RYINDEX
        dex
        stx ptr2
        bne .exit
        beq .complete
.notdata
        cmp #1
        bne .complete
        ldy RYINDEX
        lda $df00
        sta ptr2,y
        sta SIZE,y
        iny
        sty RYINDEX
        cpy #4
        bcc .exit
        lda ptr2
        ora ptr2+1
        beq .complete
        lda #2
        sta rxState
        lda #0
        sta RYINDEX
        beq .exit
.complete
        lda #0
        sta rxState
        sta RYINDEX
        lda #1
        sta RXFULL
.exit
        pla
        tay
        pla
        tax
        pla
        plp
        rti

; ---------------------------------------------------------------------------
; Macro e dati
; ---------------------------------------------------------------------------
row_off_lo
        !byte <0,<40,<80,<120,<160,<200,<240,<280,<320,<360,<400
        !byte <440,<480,<520,<560,<600,<640,<680,<720,<760,<800
        !byte <840,<880,<920,<960
row_off_hi
        !byte >0,>40,>80,>120,>160,>200,>240,>280,>320,>360,>400
        !byte >440,>480,>520,>560,>600,>640,>680,>720,>760,>800
        !byte >840,>880,>920,>960

page_list_lo
        !byte <100,<101,<102,<103,<120,<121,<130,<140,<150,<160,<200,<401
page_list_hi
        !byte >100,>101,>102,>103,>120,>121,>130,>140,>150,>160,>200,>401

menu_line_lo
        !byte <ml0,<ml1,<ml2,<ml3,<ml4,<ml5,<ml6,<ml7,<ml8,<ml9,<ml10,<ml11
menu_line_hi
        !byte >ml0,>ml1,>ml2,>ml3,>ml4,>ml5,>ml6,>ml7,>ml8,>ml9,>ml10,>ml11

; titoli grandi per il top delle pagine (stesso ordine di page_list)
title_lo
        !byte <t0,<t1,<t2,<t3,<t4,<t5,<t6,<t7,<t8,<t9,<t10,<t11
title_hi
        !byte >t0,>t1,>t2,>t3,>t4,>t5,>t6,>t7,>t8,>t9,>t10,>t11
t0      !text "INDICE GENERALE",0
t1      !text "ULTIM'ORA",0
t2      !text "24 ORE",0
t3      !text "PRIMA",0
t4      !text "POLITICA",0
t5      !text "CRONACA",0
t6      !text "ECONOMIA",0
t7      !text "DALL'ITALIA",0
t8      !text "DAL MONDO",0
t9      !text "CULTURE",0
t10     !text "SPORT",0
t11     !text "ALMANACCO",0

; codici screen liberi (41) usati per i tile del titolo grande
tile_codes
        !byte 28,30,31,64
        !byte 91,92,93,94,95,96,97,98,99,100,101,102,103,104
        !byte 105,106,107,108,109,110,111,112,113,114,115,116,117,118
        !byte 119,120,121,122,123,124,125,126,127
nibble_expand
        !byte $00,$03,$0c,$0f,$30,$33,$3c,$3f
        !byte $c0,$c3,$cc,$cf,$f0,$f3,$fc,$ff

ml0     !text "100  INDICE GENERALE",0
ml1     !text "101  ULTIM'ORA",0
ml2     !text "102  24 ORE",0
ml3     !text "103  PRIMA",0
ml4     !text "120  POLITICA",0
ml5     !text "121  CRONACA",0
ml6     !text "130  ECONOMIA",0
ml7     !text "140  DALL'ITALIA",0
ml8     !text "150  DAL MONDO",0
ml9     !text "160  CULTURE",0
ml10    !text "200  SPORT",0
ml11    !text "401  ALMANACCO",0

str_title          !text "RAI TELEVIDEO",0
str_subtitle       !text "TELEVIDEO RAI VIA ESP32",0
str_menu_help1     !text "SU/GIU: SELEZIONA   INVIO: APRI",0
str_menu_help2     !text "PAGINE TELEVIDEO DIRETTE DA RAI",0
str_menu_help3     !text "Q: ESCI",0
str_page_help      !text "SU/GIU=PAG SX/DX=SOTTOPAG F1=MENU Q=ESC",0
str_status_pag     !text "PAG",0
str_status_lb      !text "[",0
str_status_slash   !text "/",0
str_status_tail    !text "]  NUMERO+INVIO=OK",0
str_loading        !text "CARICAMENTO PAGINA ",0
str_input_prefix   !text "PAGINA ",0
str_err1           !text "ERRORE DI COMUNICAZIONE",0
str_err2           !text "CONTROLLA ESP32 E SERVER PC",0
str_err3           !text "PREMI R PER RIPROVARE",0
; messaggio per input_enter (placeholder non usato)
str_placeholder    !text 0

; ---------------------------------------------------------------------------
; Variabili
; ---------------------------------------------------------------------------
SIZE        !byte 0,0,0,0
rxState     !byte 0
RXFULL      !byte 0
RYINDEX     !byte 0
wait_t0     !byte 0
wait_wrap   !byte 0

cur_page    !word 0
new_page    !word 0
cur_sub     !byte 0
sub_count   !byte 1
sub_str     !fill 8,0
cur_idx     !byte 0
menu_idx    !byte 0
new_list_idx !byte 0
input_len   !byte 0
input_buf   !byte 0,0,0,0
input_display !byte 0,0,0,0,0,0

page_digits !byte 48,48,48,0
idx_digits  !byte 48,48,0
tot_digits  !byte 48,48,0

text_color  !byte 0
text_rev    !byte 0
fill_code   !byte 0
fill_color  !byte 0
tmp_col     !byte 0
tmp_row     !byte 0
tmp_code    !byte 0
tmp_color   !byte 0
tmp_idx     !byte 0
tmp_len     !byte 0
tmp_rem     !byte 0
tmp_digit   !byte 0
fmt_lo      !byte 0
fmt_hi      !byte 0

clock_valid    !byte 0
date_valid     !byte 0
clock_hm       !byte 0,0
clock_sec_last !byte 0
clk_raw        !byte 0
clk_hr         !byte 0
clk_min        !byte 0
clk_sec        !byte 0
date_buf       !byte 0,0,0,0,0,0,0,0,0
big_len        !byte 0
big_pos        !byte 0
big_startcol   !byte 0
big_ucount     !byte 0
big_uidx       !byte 0
big_slot       !byte 0
big_quad       !byte 0
big_col        !byte 0
big_row        !byte 0
big_char       !byte 0
big_srcbyte    !byte 0
tmp_lo         !byte 0
tmp_hi         !byte 0
big_uniq       !fill 16,0

!ifdef MOCK {
        !src "televideo_mock.inc"
}

#ifndef PRACTICE_STRIP_H
#define PRACTICE_STRIP_H

#include "types.h"

/* The timing strip (Inspect, "Timing strip"; docs/build.md, "The timing strip"). While it is on, a thread of the
 * practice code takes every video interrupt before the game's scheduler. It writes a band of black and white blocks
 * into the bottom of the frame buffer on the screen, then passes the interrupt on. A capture of the video can be
 * decoded with tools/stripdecode.py. With the setting off, the interrupts go to the scheduler as in retail. */

/* The band's place in the 320 by 240 frame buffer: a ruler row, then the data rows, each STRIP_BLOCK_H lines high and
 * STRIP_COLS blocks of STRIP_BLOCK_W pixels wide. tools/stripdecode.py has the same numbers. */
#define STRIP_X 16
#define STRIP_Y 204
#define STRIP_BLOCK_W 8
#define STRIP_BLOCK_H 4
#define STRIP_COLS 36
#define STRIP_DATA_ROWS 6
#define STRIP_BITS (STRIP_COLS * STRIP_DATA_ROWS)
/* The values of one video frame, then a CRC-16 of them. */
#define STRIP_PAYLOAD 24
#define STRIP_BYTES (STRIP_PAYLOAD + 2)
#define STRIP_VERSION 1
/* The last values written, for the tests: entry n holds the values of a video interrupt whose count is n modulo
 * STRIP_LOG. */
#define STRIP_LOG 64

typedef struct Strip {
    /* 0x00 */ u8 on;      /* the thread takes the video interrupts */
    /* 0x01 */ u8 valid;   /* the frame buffer on the screen holds the band of lastBits */
    /* 0x02 */ u8 missed;  /* interrupts that the thread did not see, as far as it can tell (at most 255) */
    /* 0x03 */ u8 outside; /* interrupts on which the screen showed a buffer other than the game's two (at most 255) */
    /* 0x04 */ u32 vis;     /* interrupts handled while on */
    /* 0x08 */ u32 costLast; /* CPU counts of the last interrupt's work */
    /* 0x0C */ u32 costMax;  /* the most counts of one interrupt's work */
    /* 0x10 */ u32 costSum;  /* CPU counts of all the interrupts' work */
    /* 0x14 */ u32 logCount; /* entries written to log */
    /* 0x18 */ u8 log[STRIP_LOG][STRIP_PAYLOAD];
} Strip;

extern Strip strip;
/* The frame built into each of the game's two frame buffers: the low byte of dispFrameCount, and STRIP_TAG_TEXT when
 * the practice code drew text on it. The draw thread writes them (PracticePrintTimers). */
#define STRIP_TAG_TEXT 0x100
extern u16 stripTag[2];
/* Controller reads (the controller thread's frame messages), counted by the input layer. */
extern u16 stripReads;

/* Starts or stops the strip to match settings.timingStrip. Called at boot and by the game thread. */
void StripApply(void);

#endif

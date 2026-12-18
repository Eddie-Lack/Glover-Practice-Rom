/* The timing strip (strip.h; docs/build.md, "The timing strip"). */
#include "game.h"
#include "menu.h"
#include "practice.h"
#include "settings.h"
#include "strip.h"

Strip strip;
u16 stripTag[2];
u16 stripReads;

_Static_assert(__builtin_offsetof(Strip, vis) == 0x04 && __builtin_offsetof(Strip, costMax) == 0x0C &&
                   __builtin_offsetof(Strip, costSum) == 0x10 && __builtin_offsetof(Strip, logCount) == 0x14 &&
                   __builtin_offsetof(Strip, log) == 0x18,
               "tests/strip.py has the offsets");
_Static_assert(STRIP_BYTES * 8 <= STRIP_BITS, "the data rows hold the values and the CRC");
_Static_assert(STRIP_Y + (STRIP_DATA_ROWS + 1) * STRIP_BLOCK_H <= 236, "the NTSC picture shows lines 0 to 236");
_Static_assert(STRIP_X + STRIP_COLS * STRIP_BLOCK_W <= 320 - 16, "the band keeps 16 pixels from each side");

/* libultra and the scheduler, as the game links them. */
void osCreateThread(void *thread, s32 id, void (*entry)(void *), void *arg, void *sp, OSPri pri);
void osStartThread(void *thread);
s32 osSendMesg(OSMesgQueue *mq, void *msg, s32 flag);
void osViSetEvent(OSMesgQueue *mq, void *msg, u32 retraceCount);
extern s16 schedRetraceCounts[2];
extern u8 codeDrawingRequest;
extern u8 mainThread[];
extern OSMesgQueue dmaMessageQ;
/* Functions whose code tells what the game thread is doing; each range ends where the next function starts. */
extern u8 DecompressWriteByte[], DoBoss[];       /* decompress.c, after memset */
extern u8 PlaySample[];                           /* the end of PrepareSong */
extern u8 MusHandleAsk[], MusHandleSetVolume[];   /* libmus */
extern u8 CollideActorInsideSphere[];             /* the end of StopDrawing and StartDrawing */

#define VIDEO_MSG ((void *)666)     /* nnsched.h: the message of a video interrupt */
#define SCHED_RETRACE_MQ 0x74       /* NNSched.retraceMQ */
#define MESG_QUEUE_VALID_COUNT 0x08 /* OSMesgQueue.validCount */
#define THREAD_RA 0x104             /* OSThread.context.ra, the low word */
#define THREAD_PC 0x11C             /* OSThread.context.pc */
#define OS_THREAD_SIZE 0x1B0
/* Above the scheduler (120) and below the PI manager (150) and the VI manager (254). */
#define STRIP_PRIORITY 125
#define FB_WIDTH 320
#define WHITE 0xFFFFFFFFu /* two RGBA 5551 pixels */
#define BLACK 0x00010001u
#define COST_UNIT 1500 /* CPU counts in 32 microseconds */

/* What the game thread does at the interrupt (payload byte 20, the high half). tools/stripdecode.py has the names. */
enum {
    ACT_WAIT_FRAME, /* waits for its next frame message */
    ACT_RUN,        /* runs the game's code */
    ACT_WAIT_DMA,   /* waits for a DMA from the cartridge */
    ACT_WAIT_OTHER, /* waits on another message queue */
    ACT_MUSIC,      /* waits for the music driver (PrepareSong) */
    ACT_DECOMPRESS, /* decompresses a file */
    ACT_WAIT_DRAW,  /* waits for the draw thread (StopDrawing, StartDrawing) */
    ACT_PRACTICE,   /* runs the practice code */
    ACT_OTHER,      /* any other thread state */
};

#define OS_STATE_RUNNABLE 2
#define OS_STATE_RUNNING 4

static u8 threadMem[OS_THREAD_SIZE] __attribute__((aligned(8)));
static u8 threadStack[0x600] __attribute__((aligned(16)));
static u8 queueMem[OS_MESG_QUEUE_SIZE] __attribute__((aligned(8)));
static void *queueBuf[8];
static u8 created;

static void *lastFb;
static u16 lastVi;
static u16 msgs;  /* frame messages that the scheduler sent */
static u16 swaps; /* interrupts on which the screen changed to the other buffer */
static u16 shown; /* the tag of the frame on the screen */
static u8 lastBits[STRIP_BITS / 8];

static int In(u32 pc, const void *start, const void *end) {
    return pc >= (u32)start && pc < (u32)end;
}

static u8 Activity(void) {
    OSThread *t = (OSThread *)mainThread;
    u16 state = *(volatile u16 *)&t->state;
    u32 pc = *(volatile u32 *)(mainThread + THREAD_PC);
    u32 ra = *(volatile u32 *)(mainThread + THREAD_RA);

    if (state == OS_STATE_WAITING) {
        void *q = *(void *volatile *)&t->queue;
        if (q == &main_msgQ) {
            return ACT_WAIT_FRAME;
        }
        return q == &dmaMessageQ ? ACT_WAIT_DMA : ACT_WAIT_OTHER;
    }
    if (state != OS_STATE_RUNNABLE && state != OS_STATE_RUNNING) {
        return ACT_OTHER;
    }
    if (In(pc, PrepareSong, PlaySample) || (In(pc, MusHandleAsk, MusHandleSetVolume) && In(ra, PrepareSong, PlaySample))) {
        return ACT_MUSIC;
    }
    if (In(pc, DecompressWriteByte, DoBoss)) {
        return ACT_DECOMPRESS;
    }
    if (In(pc, StopDrawing, CollideActorInsideSphere)) {
        return ACT_WAIT_DRAW;
    }
    if (pc >= 0x80400000 && pc < 0x80800000) {
        return ACT_PRACTICE;
    }
    return ACT_RUN;
}

static u32 QueueCount(OSMesgQueue *q) {
    s32 n = *(volatile s32 *)((u8 *)q + MESG_QUEUE_VALID_COUNT);
    return n < 0 ? 0 : n > 15 ? 15 : (u32)n;
}

/* CRC-16/CCITT-FALSE: polynomial 0x1021, start 0xFFFF. A table of each byte's CRC keeps the strip's time short. */
static u16 crcTable[256];

static void CrcInit(void) {
    for (int i = 0; i < 256; i++) {
        u16 crc = (u16)(i << 8);
        for (int b = 0; b < 8; b++) {
            crc = (crc & 0x8000) ? (u16)((crc << 1) ^ 0x1021) : (u16)(crc << 1);
        }
        crcTable[i] = crc;
    }
}

static u16 Crc16(const u8 *p, int n) {
    u16 crc = 0xFFFF;

    for (int i = 0; i < n; i++) {
        crc = (u16)((crc << 8) ^ crcTable[(crc >> 8) ^ p[i]]);
    }
    return crc;
}

static void Put16(u8 *p, u32 v) {
    p[0] = (u8)(v >> 8);
    p[1] = (u8)v;
}

/* Eight pixels of one color: two 64-bit stores, each one transfer on the bus. The color's two pixels repeat in both
 * halves. */
static inline void Fill16(volatile u32 *p, u32 color) {
    u32 a, b;

    __asm__ volatile(".set push\n\t"
                     ".set gp=64\n\t"
                     "dsll32 %0, %2, 0\n\t"
                     "dsrl32 %1, %0, 0\n\t"
                     "or %0, %0, %1\n\t"
                     "sd %0, 0(%3)\n\t"
                     "sd %0, 8(%3)\n\t"
                     ".set pop"
                     : "=&r"(a), "=&r"(b)
                     : "r"(color), "r"(p)
                     : "memory");
}

/* One block of the band. FB is the buffer's uncached address: the VI reads RDRAM, not the CPU's cache. Row 0 is the
 * ruler. */
static void Block(u32 *fb, int col, int row, u32 color) {
    u32 *p = fb + ((STRIP_Y + row * STRIP_BLOCK_H) * FB_WIDTH + STRIP_X + col * STRIP_BLOCK_W) / 2;

    for (int l = 0; l < STRIP_BLOCK_H; l++, p += FB_WIDTH / 2) {
        Fill16(p, color);
    }
}

static void Interrupt(void) {
    u32 t0 = osGetCount();
    u16 vi = (u16)__osViIntrCount;
    void *fb = osViGetCurrentFramebuffer();
    int index = fb == (void *)cfb_16_a ? 0 : fb == (void *)cfb_16_b ? 1 : -1;
    int changed = fb != lastFb;
    int missed = strip.valid && (u16)(vi - lastVi) != 1;
    u8 p[STRIP_BYTES];
    u8 bits[STRIP_BITS / 8];
    u8 flags = 0;

    if (changed) {
        swaps++;
        if (index >= 0) {
            shown = stripTag[index];
        }
    }
    /* The scheduler runs next and sends a frame message when this test holds (nnScEventHandler, sched.c). */
    if (schedRetraceCounts[0] + 1 >= desiredFrameRate && gfxTasks == 0) {
        msgs++;
        flags |= 0x01;
    }
    flags |= (gfxTasks != 0) << 1;
    flags |= (codeDrawingRequest == 0) << 2;
    flags |= (gfxIsDrawing == 0) << 3;
    flags |= (eepromMessageQueue[0] != 0) << 4;
    flags |= (controllerBusy != 0) << 5;
    flags |= (gamePaused != 0) << 6;
    flags |= (menuOpen != 0) << 7;
    u32 cost = (strip.costLast + COST_UNIT - 1) / COST_UNIT;

    p[0] = STRIP_VERSION;
    p[1] = flags;
    Put16(p + 2, vi);
    Put16(p + 4, t0 >> 8);
    Put16(p + 6, msgs);
    Put16(p + 8, stripReads);
    Put16(p + 10, (u32)frameCount2);
    Put16(p + 12, (u32)frameCount);
    Put16(p + 14, (u32)dispFrameCount);
    Put16(p + 16, swaps);
    p[18] = (u8)shown;
    p[19] = (u8)gameInfo.level;
    p[20] = (u8)((gameInfo.mode & 15) | Activity() << 4);
    p[21] = (u8)practice.levelStarts;
    p[22] = (u8)(QueueCount(&main_msgQ) | QueueCount(&gfx_msgQ) << 4);
    p[23] = (u8)((desiredFrameRate & 3) | ((shown & STRIP_TAG_TEXT) ? 4 : 0) | (missed ? 8 : 0) |
                 (cost > 15 ? 15 : cost) << 4);
    Put16(p + STRIP_PAYLOAD, Crc16(p, STRIP_PAYLOAD));

    u8 *log = strip.log[vi % STRIP_LOG];
    for (int i = 0; i < STRIP_PAYLOAD; i++) {
        log[i] = p[i];
    }
    strip.logCount++;
    for (u32 i = 0; i < sizeof(bits); i++) {
        bits[i] = i < STRIP_BYTES ? p[i] : 0;
    }

    if (index < 0) {
        /* The loader's screen or another buffer: not drawn on. The next buffer of the game's gets the whole band. */
        strip.valid = 0;
        if (strip.outside < 255) {
            strip.outside++;
        }
    } else {
        u32 *base = (u32 *)(((u32)fb & 0x1FFFFFFF) | 0xA0000000);
        /* The buffer on the screen changed at this interrupt: it holds a new picture without the band. Otherwise it
         * still holds the band of the last interrupt, and only the blocks that changed are written. */
        /* Every 16 video frames the whole band is written again: something else may have drawn over it. */
        int all = changed || !strip.valid || (vi & 15) == 0;
        if (all) {
            for (int c = 0; c < STRIP_COLS; c++) {
                Block(base, c, 0, (c & 1) ? BLACK : WHITE);
            }
        }
        for (u32 byte = 0; byte < sizeof(bits); byte++) {
            u8 diff = all ? 0xFF : bits[byte] ^ lastBits[byte];
            for (int b = 0; diff != 0; b++, diff <<= 1) {
                if (diff & 0x80) {
                    int i = byte * 8 + b;
                    Block(base, i % STRIP_COLS, 1 + i / STRIP_COLS, (bits[byte] << b & 0x80) ? WHITE : BLACK);
                }
            }
        }
        for (u32 i = 0; i < sizeof(bits); i++) {
            lastBits[i] = bits[i];
        }
        strip.valid = 1;
    }
    if (missed && strip.missed < 255) {
        strip.missed++;
    }
    lastFb = fb;
    lastVi = vi;
    strip.vis++;
    strip.costLast = osGetCount() - t0;
    strip.costSum += strip.costLast;
    if (strip.costLast > strip.costMax) {
        strip.costMax = strip.costLast;
    }
}

/* Takes each video interrupt before the scheduler, then passes it on. A message that comes after the strip was
 * turned off is passed on too. */
static void Thread(void *arg) {
    (void)arg;
    for (;;) {
        void *msg;
        osRecvMesg((OSMesgQueue *)queueMem, &msg, OS_MESG_BLOCK);
        if (strip.on) {
            Interrupt();
        }
        osSendMesg((OSMesgQueue *)(sched + SCHED_RETRACE_MQ), msg, OS_MESG_NOBLOCK);
    }
}

void StripApply(void) {
    u8 on = settings.timingStrip != 0;

    if (on == strip.on) {
        return;
    }
    if (!created) {
        CrcInit();
        osCreateMesgQueue((OSMesgQueue *)queueMem, queueBuf, ARRAY_COUNT(queueBuf));
        osCreateThread(threadMem, 8, Thread, NULL, threadStack + sizeof(threadStack), STRIP_PRIORITY);
        osStartThread(threadMem);
        created = 1;
    }
    strip.valid = 0;
    lastFb = NULL;
    strip.on = on;
    /* nnScCreateScheduler asks for every interrupt (numFields 1), as this does. */
    osViSetEvent(on ? (OSMesgQueue *)queueMem : (OSMesgQueue *)(sched + SCHED_RETRACE_MQ), VIDEO_MSG, 1);
}

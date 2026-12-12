#pragma once

#include <stdlib.h>
#include "esp_heap_caps.h"

#ifdef __cplusplus
extern "C" {
#endif

/* helix 解码器 8 块缓冲合计约 45KB，原来裸 malloc 全部落内部 RAM。
   S31 内部 RAM 极紧（运行期 free 仅 ~20KB），蓝牙 ACL 挂着时再被 BT 栈
   吃几十 KB，WiFi 连帧内存都分不出来（m f null）——而蓝牙音箱场景下
   TTS 播报（触发 helix 分配）恰恰发生在蓝牙挂着的时候。
   改为 PSRAM 优先：OCT 200MHz 下 helix 软解码吞吐足够，失败再退内部 RAM。 */
static inline void* helix_malloc(int size)
{
#if defined(CONFIG_SPIRAM)
    void *p = heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p) return p;
#endif
    return heap_caps_malloc(size, MALLOC_CAP_8BIT);
}
static inline void  helix_free(void *ptr)  { free(ptr); }

#ifdef __cplusplus
}
#endif

/**
 * @file lv_malloc_core.c
 */

/*********************
 *      INCLUDES
 *********************/
#include "../lv_mem.h"
#if LV_USE_STDLIB_MALLOC == LV_STDLIB_CLIB
#include "../../stdlib/lv_mem.h"
#include <stdlib.h>
#if defined(ESP_PLATFORM)
#include "esp_heap_caps.h"
#endif

/*********************
 *      DEFINES
 *********************/

/**********************
 *      TYPEDEFS
 **********************/

/**********************
 *  STATIC PROTOTYPES
 **********************/

/**********************
 *  STATIC VARIABLES
 **********************/

/**********************
 *      MACROS
 **********************/
/**********************
 *   GLOBAL FUNCTIONS
 **********************/

void lv_mem_init(void)
{
    return; /*Nothing to init*/
}

void lv_mem_deinit(void)
{
    return; /*Nothing to deinit*/

}

lv_mem_pool_t lv_mem_add_pool(void * mem, size_t bytes)
{
    /*Not supported*/
    LV_UNUSED(mem);
    LV_UNUSED(bytes);
    return NULL;
}

void lv_mem_remove_pool(lv_mem_pool_t pool)
{
    /*Not supported*/
    LV_UNUSED(pool);
    return;
}

/* LVGL 内存池位置开关：1 = 优先 PSRAM（省内部 RAM），0 = 普通 malloc（内部 RAM）。
   实测同一开机点内部 RAM 余量：PSRAM=5742B/最大块2304B，内部=1086B/最大块896B。
   注：曾怀疑它导致麦克风强噪声，后经旧固件 memfix23 复测同样有噪声，确认是
   环境噪声，与本改动无关。SPI 刷屏 DMA 缓冲不经过这里（eeui_port 单独用
   MALLOC_CAP_INTERNAL|MALLOC_CAP_DMA），故无 cache 一致性/DMA 问题。 */
#define LV_MEM_USE_PSRAM 1

void * lv_malloc_core(size_t size)
{
#if defined(ESP_PLATFORM) && LV_MEM_USE_PSRAM
    // 优先 PSRAM，省内部 RAM；失败回退内部 RAM（小对象/碎片兜底）
    // 说明：LVGL 只在 CPU 侧读写这些对象，SPI 刷屏 DMA 缓冲由 eeui_port
    // 单独用内部 DMA 内存分配，不经此处，故无需 cache 同步。
    void * p = heap_caps_malloc(size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p == NULL) {
        p = heap_caps_malloc(size, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    return p;
#else
    return malloc(size);
#endif
}

void * lv_realloc_core(void * p, size_t new_size)
{
#if defined(ESP_PLATFORM) && LV_MEM_USE_PSRAM
    if (p == NULL) return lv_malloc_core(new_size);
    void * np = heap_caps_realloc(p, new_size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (np == NULL) {
        np = heap_caps_realloc(p, new_size, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    }
    return np;
#else
    return realloc(p, new_size);
#endif
}

void lv_free_core(void * p)
{
#if defined(ESP_PLATFORM) && LV_MEM_USE_PSRAM
    heap_caps_free(p);
#else
    free(p);
#endif
}

void lv_mem_monitor_core(lv_mem_monitor_t * mon_p)
{
    /*Not supported*/
    LV_UNUSED(mon_p);
    return;
}

lv_result_t lv_mem_test_core(void)
{
    /*Not supported*/
    return LV_RESULT_OK;
}

/**********************
 *   STATIC FUNCTIONS
 **********************/

#endif /*LV_STDLIB_CLIB*/

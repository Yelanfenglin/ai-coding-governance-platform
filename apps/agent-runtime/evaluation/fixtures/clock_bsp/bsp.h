#ifndef CLOCK_EVAL_BSP_H
#define CLOCK_EVAL_BSP_H
#include <stdint.h>

#define KEY_MODE 1u
#define KEY_UP 2u
#define KEY_SET 4u
#define ORIENT_UP 0u
#define ORIENT_DOWN 1u
#define ORIENT_FLAT 2u
#define ICON_TIME_EDIT 1u
#define ICON_ALARM_EDIT 2u
#define ICON_ALARM_ENABLED 4u

/* Supplied software board, not a claim about any physical MCU/peripheral. */
typedef struct {
    uint32_t now_ms, service_calls;
    uint8_t keys, orientation;
    uint8_t digits[4], colon, icons, buzzer, matrix[8];
} BspModel;
extern BspModel bsp_model;

void BSP_Init(void);
void BSP_Service(void);
uint32_t BSP_Millis(void);
uint8_t BSP_Keys(void);
uint8_t BSP_Orientation(void);
void BSP_Display(uint8_t h10, uint8_t h1, uint8_t m10, uint8_t m1,
                 uint8_t colon, uint8_t icons);
void BSP_Matrix(const uint8_t rows[8]);
void BSP_Buzzer(uint8_t on);
#endif

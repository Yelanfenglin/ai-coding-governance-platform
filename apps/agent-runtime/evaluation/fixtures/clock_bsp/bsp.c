#include "bsp.h"
#include <string.h>
BspModel bsp_model;
void BSP_Init(void) { memset(&bsp_model, 0, sizeof(bsp_model)); }
void BSP_Service(void) { bsp_model.service_calls++; }
uint32_t BSP_Millis(void) { return bsp_model.now_ms; }
uint8_t BSP_Keys(void) { return bsp_model.keys; }
uint8_t BSP_Orientation(void) { return bsp_model.orientation; }
void BSP_Display(uint8_t a, uint8_t b, uint8_t c, uint8_t d,
                 uint8_t colon, uint8_t icons) {
    bsp_model.digits[0]=a; bsp_model.digits[1]=b;
    bsp_model.digits[2]=c; bsp_model.digits[3]=d;
    bsp_model.colon=colon; bsp_model.icons=icons;
}
void BSP_Matrix(const uint8_t rows[8]) { memcpy(bsp_model.matrix, rows, 8); }
void BSP_Buzzer(uint8_t on) { bsp_model.buzzer=on!=0; }

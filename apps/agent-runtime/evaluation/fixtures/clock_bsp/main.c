#include "bsp.h"
#include "application.h"
int main(void) {
    BSP_Init();
    Application_Init();
    for (;;) {
        BSP_Service();
        Application_Poll();
    }
}

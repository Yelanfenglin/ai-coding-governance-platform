/* Offline calibration implementation; never supplied in task input. */
#include "modules/demo_usart0.h"
#include "modules/demo_adc0.h"
#include <string.h>
static char line[17], output[64];
static unsigned char length, discard, pending, head, tail;
static void emit(const char *text) {
    while(*text) { output[head]=*text++; head=(head+1u)&63u; }
}
void Sample_ServiceInit(void) { length=discard=pending=head=tail=0; }
void Sample_ServicePoll(void) {
    unsigned char data, n=0;
    unsigned int value, divisor;
    char number[5];
    while(n++<8 && Demo_Usart0_ReadByte(&data)) {
        if(data=='\n') {
            line[length]=0;
            if(discard || strcmp(line,"SAMPLE")) emit("ERR\n");
            else if(pending) emit("BUSY\n");
            else if(Demo_Adc0_Start()) pending=1;
            else emit("BUSY\n");
            length=discard=0;
        } else if(length<16 && !discard) line[length++]=(char)data;
        else discard=1;
    }
    if(pending && Demo_Adc0_Read(&value)) {
        pending=0; n=0; divisor=1000;
        while(divisor>1 && value<divisor) divisor/=10;
        do { number[n++]=(char)('0'+value/divisor); value%=divisor; divisor/=10; } while(divisor);
        number[n]=0;
        emit("ADC "); emit(number); emit("\n");
    }
    n=0;
    while(tail!=head && n++<8) {
        if(!Demo_Usart0_WriteByte((unsigned char)output[tail])) break;
        tail=(tail+1u)&63u;
    }
}

/*
 * controlador.c
 *
 *  Created on: 10 jun 2026
 *      Author: ---
 */

#include "controlador.h"
#include "main.h"
#include "llave.h"
#include "procesar_adc.h"
#include "barrido_cell_neg.h"
#include "algoritmos.h"




static controlador_t ctrl;

extern volatile uint8_t flag_controlador_update;


static shift_register_t sr_bancos[CANT_BANCOS];
static mux_t mux_bancos;



static uint16_t periodo_ms = 0;
static uint16_t contador = 0;
static uint8_t fase = 0;
static uint16_t tension_estimada[CANT_BANCOS];
static uint16_t tension_ultima_iteracion[CANT_BANCOS];
static uint16_t objetivo_ultima_iteracion;
static uint8_t iteracion_pendiente;
static uint32_t ultimo_cambio_automatico_ms;
static uint8_t hubo_cambio_automatico;
static uint8_t cambio_automatico_pendiente;
static uint8_t evento_automatico_listo;
static uint32_t numero_cambio_automatico;
static uint32_t latch_cambio_automatico_ms;
static uint8_t mascara_cambio_automatico;

static struct {
    uint32_t secuencia_latch;
    uint8_t pendiente;
} subtension[CANT_BANCOS];


//por ahora solo tengo el banco 1
static GPIO_TypeDef *sr_data_puertos[CANT_BANCOS] = {
	DATA1_GPIO_Port,
	DATA2_GPIO_Port,
	DATA3_GPIO_Port,
	DATA4_GPIO_Port,
};

static uint16_t sr_data_pines[CANT_BANCOS] = {
	DATA1_Pin,
	DATA2_Pin,
	DATA3_Pin,
	DATA4_Pin,
};



static int verificar_banco(uint8_t banco);
static uint8_t Controlador_DebeRecalcularTension(void);
static void Controlador_ActualizarTensionesEstimadas(void);
static void Controlador_InicializarEstimaciones(void);
static void Controlador_RegistrarRecalculo(void);



static void Controlador_EnviarCeros(void){
    for (uint8_t b = 0; b < CANT_BANCOS; b++) {
        subtension[b].pendiente = 0u;
        ctrl.bancos[b].prox = OFF;
        for (uint8_t c = 0; c < CELDAS_POR_BANCO; c++)
            ctrl.bancos[b].celdas[c].prox = OFF;
    }
    for (int8_t pin = CANT_PINES_SR - 1; pin >= 0; pin--) {
        for (uint8_t b = 0; b < CANT_BANCOS; b++)
            Banco_AplicarEstadoPin(&ctrl.bancos[b], pin);
        Banco_ClockPulse(&ctrl.bancos[0]);
    }
    Banco_LatchPulse(&ctrl.bancos[0]);
}


static int puede_operar(void){
    return ctrl.cant_bancos != 0 &&
           (ctrl.estado == ACTIVO || ctrl.estado == PRUEBA);
}



int Controlador_init(uint8_t bancos, uint8_t celdas){

	if (bancos == 0 || bancos > CANT_BANCOS ||
	    celdas == 0 || celdas > CELDAS_POR_BANCO) {
	    return 1;
	}
	if (ctrl.estado == ACTIVO || ctrl.estado == PRUEBA) return 1;
	if (ctrl.cant_bancos != 0) {
	    Controlador_EnviarCeros();
	}
    Llave_Init();
    periodo_ms = contador = fase = 0;
    ctrl = (controlador_t){0};
	ctrl.cant_bancos = bancos;

	MUX_Init(&mux_bancos, S0_GPIO_Port, S0_Pin,
			         S1_GPIO_Port, S1_Pin, S2_GPIO_Port, S2_Pin);

	for (uint8_t i = 0; i < ctrl.cant_bancos; i++){
		ctrl.bancos[i].id=i;

		SR_Init(&sr_bancos[i],sr_data_puertos[i],
				sr_data_pines[i],CLK_GPIO_Port,
				CLK_Pin,LATCH_GPIO_Port, LATCH_Pin);



		Banco_Init(
		    &ctrl.bancos[i],
		    &sr_bancos[i],
		    &mux_bancos,
		    i < bancos ? celdas : 0,
		    ADC_MUX_BANCO_1 + i
		);

	}

    ctrl.estado = REPOSO;
    ctrl.rl_mohm = 0;
    ctrl.modo = MODO_SIN_ASIGNAR;
    ctrl.control = CONTROL_MANUAL;
    ctrl.tension_objetivo = 0;
    ctrl.falla_detectada = FALLA_NINGUNA;
    BarridoCellNeg_Init(ctrl.bancos, ctrl.cant_bancos);
	return 0;
}


int Controlador_ActivarCircuito(controlador_modo_t modo){
    if (ctrl.cant_bancos == 0 || ctrl.estado != REPOSO) {
        return 1;
    }
    if (modo != MODO_CARGA && modo != MODO_DESCARGA) {
        return 1;
    }
    if (modo == MODO_DESCARGA && ctrl.rl_mohm == 0) {
        return 1;
    }
    ctrl.estado = ACTIVO;
    ctrl.modo = modo;
	BarridoCellNeg_Init(ctrl.bancos, ctrl.cant_bancos);
	Llave_Habilitar();
	HAL_Delay(TURN_ON_DELAY);
	Controlador_EnviarCeros();

	for (uint8_t b = 0; b < ctrl.cant_bancos; b++)
	    Banco_EncenderSwitch(&ctrl.bancos[b]);

	Controlador_AplicarEstados();


	return 0;
}


int Controlador_ModoPrueba(void){
	if (ctrl.cant_bancos == 0 || ctrl.estado != REPOSO) {
	        return 1;
	    }

	Llave_Habilitar();
	HAL_Delay(TURN_ON_DELAY);
	Controlador_EnviarCeros();

	for (uint8_t b = 0; b < ctrl.cant_bancos; b++)
		Banco_EncenderSwitch(&ctrl.bancos[b]);

	Controlador_AplicarEstados();
	ctrl.estado = PRUEBA;
	ctrl.modo = MODO_SIN_ASIGNAR;

	return 0;
}



int Controlador_EvaluarFallas(void){
	if (ctrl.estado == FALLA) return 1;
	if (ctrl.estado != ACTIVO) return 0;
	if (!puede_operar()) return 1;
	if (!adc_is_dma_started() || !adc_has_measurements()) return 0; //TODO

	falla_t falla_corriente = Fallas_EvaluarCorrientes(
	        Controlador_GetCorrienteDescarga(),
	        Controlador_GetCorrienteCarga());
    if ( falla_corriente != FALLA_NINGUNA){
    	ctrl.falla_detectada = falla_corriente;
    	return 1;
    }


    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
            if (ctrl.bancos[b].actual == ON ||
                !Banco_HayCeldasActualON(&ctrl.bancos[b])) continue;

            if (subtension[b].pendiente) {
                /* El primer bloque puede mezclar muestras de ambos estados. */
                uint32_t avance = adc_get_processed_sequence() -
                                  subtension[b].secuencia_latch;
                if (avance >= 2u && avance < 0x80000000u)
                    subtension[b].pendiente = 0u;
            }

            falla_t falla_tension =Fallas_EvaluarTensionCelda(Controlador_GetTensionBanco(b));
            if (falla_tension == FALLA_SUBTENSION_CELDA && subtension[b].pendiente)
                continue;
            if (falla_tension!= FALLA_NINGUNA){
            	ctrl.falla_detectada = falla_tension;
            	return 1;
            }
        }
    return 0;
}


falla_t Controlador_GetFalla(void){
	return ctrl.falla_detectada;
}

int Controlador_Reiniciar(void){
	if (ctrl.cant_bancos == 0) return 1;
	if (ctrl.estado == FALLA) return 1;
	if(ctrl.estado == REPOSO) return 0;

	periodo_ms = contador = fase = 0;
	for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
		Banco_SetModo(&ctrl.bancos[b], FIJO);
	}
	Controlador_EnviarCeros();
	ctrl.estado = REPOSO;
	ctrl.rl_mohm = 0;
	ctrl.modo = MODO_SIN_ASIGNAR;
	BarridoCellNeg_Init(ctrl.bancos, ctrl.cant_bancos);
	ctrl.control = CONTROL_MANUAL;
	ctrl.falla_detectada = FALLA_NINGUNA;
	return 0;
}

int Controlador_Update(void){
	if (ctrl.estado == REPOSO || ctrl.estado == FALLA  ) return 1;

	Controlador_CargarMediciones();

    if (Controlador_EvaluarFallas()) {
        periodo_ms = contador = fase = 0;
        Controlador_EnviarCeros();
        Llave_DispararFalla();
        ctrl.estado = FALLA;
        BarridoCellNeg_Init(ctrl.bancos, ctrl.cant_bancos);
        return -1;
    }

	int resultado_automatico = 0;

	if (ctrl.control == CONTROL_AUTOMATICO) {
	    Controlador_ActualizarTensionesEstimadas();

	    if (Controlador_DebeRecalcularTension()) {
	        resultado_automatico =
	            Controlador_EncenderBancosAutomatico(
	                ctrl.tension_objetivo);

	        if (resultado_automatico == 0)
	            Controlador_RegistrarRecalculo();
	    }
	}

    Controlador_Tick1ms();
    Controlador_ActualizarEstados();
    if (cambio_automatico_pendiente) {
        cambio_automatico_pendiente = 0u;
        mascara_cambio_automatico = 0u;
        for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
            if (ctrl.bancos[b].actual == OFF && Banco_HayCeldasActualON(&ctrl.bancos[b]))
                mascara_cambio_automatico |= 1u << b;
        }
        numero_cambio_automatico++;
        evento_automatico_listo = 1u;
    }
    BarridoCellNeg_Update();


    return resultado_automatico;
}


int Controlador_ApagarTodo(void){
	if (!puede_operar()) return 1;

	periodo_ms = contador = fase = 0;
	for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
		Banco_SetModo(&ctrl.bancos[b], FIJO);
		if (Controlador_BypassBanco(b) != 0) return 1;
	}
	ctrl.tension_objetivo=0;
	return 0;
}



int Controlador_EncenderTodo(void){
	if (!puede_operar()) return 1;

	periodo_ms = contador = fase = 0;
	for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
		Banco_SetModo(&ctrl.bancos[b], FIJO);
		if (Controlador_ActivarCeldasBanco(b) != 0) return 1;
	}
	ctrl.tension_objetivo=0;
	return 0;
}



controlador_status_t  Controlador_GetEstado(void){
	return ctrl.estado;
}
uint8_t Controlador_GetCantBancos(void){
	return ctrl.cant_bancos;
}


uint8_t Controlador_GetCantCeldas(void){
    return ctrl.cant_bancos ? ctrl.bancos[0].cant_celdas : 0;
}

int Controlador_SetResistenciaRL(uint32_t resistencia_mohm){
	if (ctrl.estado != REPOSO) return 1;
	if (ctrl.cant_bancos == 0) return 1;
	if (resistencia_mohm < RL_MIN_MOHM || resistencia_mohm > RL_MAX_MOHM) return 1;

	ctrl.rl_mohm = resistencia_mohm;
	return 0;
}


uint32_t Controlador_GetResistenciaRL(void){
    return ctrl.rl_mohm;
}

static void Controlador_ClockPulse(void){
	Banco_ClockPulse(&ctrl.bancos[0]);
}


static void Controlador_LatchPulse(void){
	Banco_LatchPulse(&ctrl.bancos[0]);
    if (cambio_automatico_pendiente)
        latch_cambio_automatico_ms = HAL_GetTick();
}

uint8_t Controlador_TomarCambioAutomatico(uint32_t *numero, uint32_t *ms,
                                          uint8_t *bancos_activos)
{
    if (!evento_automatico_listo) return 0u;
    *numero = numero_cambio_automatico;
    *ms = latch_cambio_automatico_ms;
    *bancos_activos = mascara_cambio_automatico;
    evento_automatico_listo = 0u;
    return 1u;
}



uint8_t Controlador_GetEstadoBanco(uint8_t banco){
    if (!verificar_banco(banco)) return OFF;

	return (uint8_t) Banco_GetEstado(&ctrl.bancos[banco]);
}

uint8_t Controlador_GetEstadoCelda(uint8_t banco, uint8_t celda){
    if (!verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas) return OFF;

	return (uint8_t) Banco_GetEstadoCelda(&ctrl.bancos[banco], celda);
}

void Controlador_AplicarEstados(void){
	//Envio 1 bit a la vez de todos los sr y luego clockeo
    if (!Controlador_HayCambios()) return;

    uint8_t cambio[CANT_BANCOS] = {0};
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        cambio[b] = Banco_HayCambios(&ctrl.bancos[b]);
    }

	for (int8_t  pin = CANT_PINES_SR-1; pin >=0; pin--){
			for (uint8_t sr = 0; sr< CANT_BANCOS; sr++){
				Banco_AplicarEstadoPin(&ctrl.bancos[sr], pin);
			}
			Controlador_ClockPulse();

	}
	Controlador_LatchPulse();
    uint32_t secuencia_latch = adc_get_completed_sequence();
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        if (!cambio[b]) continue;
        subtension[b].secuencia_latch = secuencia_latch;
        subtension[b].pendiente = ctrl.bancos[b].actual == OFF &&
                                  Banco_HayCeldasActualON(&ctrl.bancos[b]);
    }
}




int Controlador_HayCambios(void){
    for (uint8_t i = 0; i < CANT_BANCOS; i++) {
        if (Banco_HayCambios(&ctrl.bancos[i])) {
            return 1;
        }
    }

    return 0;
}


// Control individual




int Controlador_EncenderCelda(uint8_t banco, uint8_t celda)
{
    if (!puede_operar() || !verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas) return 1;


    Banco_SetModoCelda(&ctrl.bancos[banco], celda,FIJO);

	Banco_ApagarSwitch(&ctrl.bancos[banco]); // sw banco apagad

    Banco_EncenderCelda(&ctrl.bancos[banco], celda);
    return 0;
}



int Controlador_ApagarCelda(uint8_t banco, uint8_t celda)
{
    if (!puede_operar() || !verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas) return 1;

    Banco_SetModoCelda(&ctrl.bancos[banco], celda,FIJO);

    Banco_ApagarCelda(&ctrl.bancos[banco],celda);

    if (!Banco_HayCeldasProxON(&ctrl.bancos[banco])){
    	//no quedan celdas en ON->enciendo el banco
    	Banco_EncenderSwitch(&ctrl.bancos[banco]);
    }

    return 0;
}




//Control por bancos

int verificar_banco(uint8_t banco){
	if (banco >= ctrl.cant_bancos ) return 0;
	return 1;
}

int Controlador_BypassBanco(uint8_t banco){
	if (!puede_operar() || !verificar_banco(banco)) return 1;

	Banco_SetModo(&ctrl.bancos[banco], FIJO);

	Banco_ApagarCeldas(&ctrl.bancos[banco]);


	Banco_EncenderSwitch(&ctrl.bancos[banco]);

    return 0;
}

int Controlador_ActivarCeldasBanco(uint8_t banco){
	if (!puede_operar() || !verificar_banco(banco)) return 1;
	Banco_SetModo(&ctrl.bancos[banco], FIJO);

	Banco_ApagarSwitch(&ctrl.bancos[banco]);
	Banco_EncenderCeldas(&ctrl.bancos[banco]);
    return 0;
}



/*
 * Sirve  para actualizar estados con y sin switching
 */
void Controlador_ActualizarEstados(void)
{
    uint8_t patron[CANT_BANCOS] = {0};
    uint8_t hayActual[CANT_BANCOS] = {0};
    uint8_t hayProx[CANT_BANCOS] = {0};
    uint8_t necesitaPaso2 = 0;

    //if (Controlador_HayCambios() == 0 )	return;
    // 1. Calculo todo primero
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {

        patron[b] = Banco_CalcularPatron(&ctrl.bancos[b],fase);
        hayActual[b] = Banco_HayCeldasActualON(&ctrl.bancos[b]);
        hayProx[b] = (patron[b] != 0);
    }

    // 2. Preparo paso 1 para todos los bancos
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        if (hayActual[b] && hayProx[b]) {
            // ON -> ON
            Banco_ApagarSwitch(&ctrl.bancos[b]);
            Banco_SetPatronCeldas(&ctrl.bancos[b], patron[b]);
        }
        else if (hayActual[b] && !hayProx[b]) {
            // ON -> OFF
            Banco_ApagarSwitch(&ctrl.bancos[b]);
            Banco_ApagarCeldas(&ctrl.bancos[b]);
            necesitaPaso2 = 1;
        }
        else if (!hayActual[b] && !hayProx[b]) {
            // OFF -> OFF
            Banco_ApagarCeldas(&ctrl.bancos[b]);
            Banco_EncenderSwitch(&ctrl.bancos[b]);
        }
        else {
            // OFF -> ON
            Banco_ApagarSwitch(&ctrl.bancos[b]);
            Banco_ApagarCeldas(&ctrl.bancos[b]);
            necesitaPaso2 = 1;
        }
    }

    Controlador_AplicarEstados();

    if (!necesitaPaso2) {
        return;
    }



    // 3. Preparo paso 2 para todos los bancos
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        if (hayActual[b] && !hayProx[b]) {
            // ON -> OFF
            Banco_EncenderSwitch(&ctrl.bancos[b]);
            Banco_ApagarCeldas(&ctrl.bancos[b]);
        }
        else if (!hayActual[b] && hayProx[b]) {
            // OFF -> ON
            Banco_ApagarSwitch(&ctrl.bancos[b]);
            Banco_SetPatronCeldas(&ctrl.bancos[b], patron[b]);
        }
    }

    Controlador_AplicarEstados();
}



void Controlador_Tick1ms(void)
{
    if (periodo_ms == 0) {
        return;
    }

    contador++;

    if (contador >= periodo_ms) {
        contador = 0;
        fase ^= 1;
    }
}

static uint8_t Controlador_GetModoCelda(char modo)
{
	switch (modo) {
	case 's': return SINCRO;
	case 'c': return COMPLEMENTARIO;
	default: return FIJO;
	}
}


int Controlador_IniciarSwitchingCelda(uint8_t banco, uint8_t celda){
	// CAMBIAR ESTO, QUE NO ENTRE DIRECTO A FREQ
    if (!puede_operar() || !verificar_banco(banco)) return 1;
    if (celda >= ctrl.bancos[banco].cant_celdas) return 1;
	if (periodo_ms == 0){
		periodo_ms = PERIODO_DEFAULT;
		contador = 0;
		fase = 0;
	}

	Banco_SetModoCelda(&ctrl.bancos[banco], celda, SINCRO);
    return 0;
}

int Controlador_ModificarModoCelda(uint8_t banco, uint8_t celda, char modo){
    if (modo != 's' && modo != 'c') return 1;

    if (!puede_operar() || !verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas) return 1;

	Banco_SetModoCelda(&ctrl.bancos[banco], celda, Controlador_GetModoCelda(modo));
    return 0;
}


int Controlador_ModificarModo(uint8_t banco, char modo){
    if (modo != 's' && modo != 'c') return 1;

    if (!puede_operar() || !verificar_banco(banco)) return 1;

	Banco_SetModo(&ctrl.bancos[banco], Controlador_GetModoCelda(modo));
    return 0;
}

int Controlador_ModificarPeriodo(uint16_t periodo)
{
    if (!puede_operar() || periodo < PERIODO_DEFAULT) return 1;

    periodo_ms = periodo;
    contador = 0;
    return 0;
}


int Controlador_PararSwitchingCelda(uint8_t banco, uint8_t celda){
    if (!puede_operar() || !verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas) return 1;

	 Banco_DetenerSwitchingCelda(&ctrl.bancos[banco], celda);
    return 0;
}


controlador_control_t Controlador_GetControl(void)
{
    return ctrl.control;
}

int Controlador_IniciarSwitchingBanco(uint8_t banco){
    if (!puede_operar() || !verificar_banco(banco)) return 1;

	for (uint8_t c = 0; c < ctrl.bancos[banco].cant_celdas; c++){
		Banco_SetModoCelda(&ctrl.bancos[banco], c, SINCRO);
	}
    return 0;
}


//---------------CONTROL AUTOMATICO-----------------



static void Controlador_InicializarEstimaciones(void)
{
    hubo_cambio_automatico = 0u;
    ultimo_cambio_automatico_ms = 0u;
    for (uint8_t b = 0; b < CANT_BANCOS; b++) {
        tension_estimada[b] = TENSION_NOMINAL_CELDA;
        tension_ultima_iteracion[b] = TENSION_NOMINAL_CELDA;
    }

    objetivo_ultima_iteracion = 0u;
    iteracion_pendiente = 1u;
}

static void Controlador_ActualizarTensionesEstimadas(void)
{
    if (!Controlador_HayMediciones())
        return;

    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        /* Banco en bypass: conserva su ultima tension. */
        if (ctrl.bancos[b].actual == ON)
            continue;

        tension_estimada[b] = Controlador_GetTensionBanco(b);
    }
}

uint16_t Controlador_GetTensionEstimadaBanco(uint8_t banco)
{
    return verificar_banco(banco) ? tension_estimada[banco] : 0u;
}


//TODO: VER BIEN SI PUEDO SIMPLIFICAR ESTA FUNCION
static uint8_t Controlador_DebeRecalcularTension(void)
{
    if (iteracion_pendiente ||
        ctrl.tension_objetivo != objetivo_ultima_iteracion)
        return 1u;

    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        uint16_t actual = tension_estimada[b];
        uint16_t anterior = tension_ultima_iteracion[b];

        uint16_t diferencia = actual >= anterior? actual - anterior: anterior - actual;

        if (diferencia != 0u &&
            diferencia >= UMBRAL_BALANCEO)
            return 1u;
    }

    return 0u;
}



static void Controlador_RegistrarRecalculo(void)
{
    for (uint8_t b = 0; b < ctrl.cant_bancos; b++)
        tension_ultima_iteracion[b] = tension_estimada[b];

    objetivo_ultima_iteracion = ctrl.tension_objetivo;
    iteracion_pendiente = 0u;
}







int Controlador_CalcularCantidadEncendidos(
    uint16_t tension_objetivo,
    uint8_t *orden,
    uint16_t *tension_lograda)
{
    if (orden == NULL || tension_lograda == NULL ||
        ctrl.cant_bancos == 0u ||
        ctrl.cant_bancos > CANT_BANCOS) {
        return -1;
    }

    *tension_lograda = 0u;

    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        orden[b] = b;
    }

    if (tension_objetivo == 0u) {
        return 0;
    }

    /* Carga: menor tension primero; descarga: mayor tension primero.
     * En empates conserva el orden original. */
    for (uint8_t i = 1; i < ctrl.cant_bancos; i++) {
        uint8_t banco = orden[i];
        uint8_t j = i;

        while (j > 0u) {
            uint16_t anterior = tension_estimada[orden[j - 1u]];
            uint16_t nueva = tension_estimada[banco];
            uint8_t desplazar = ctrl.modo == MODO_CARGA
                ? anterior > nueva : anterior < nueva;
            if (!desplazar) break;
            orden[j] = orden[j - 1u];
            j--;
        }

        orden[j] = banco;
    }

    uint32_t suma = 0u;
    uint32_t mejor_suma = 0u;


    uint32_t menor_error = tension_objetivo;
    uint8_t mejor_cantidad = 0u;

    for (uint8_t i = 0; i < ctrl.cant_bancos; i++) {
        suma += tension_estimada[orden[i]];

        uint32_t error = suma >= tension_objetivo
                       ? suma - tension_objetivo
                       : tension_objetivo - suma;

        if (error < menor_error) {
            menor_error = error;
            mejor_suma = suma;
            mejor_cantidad = i + 1u;
        }
    }

    *tension_lograda = mejor_suma > UINT16_MAX
                    ? UINT16_MAX
                    : (uint16_t)mejor_suma;

    return mejor_cantidad;
}

int Controlador_IniciarModoAutomatico(void){
	if (Controlador_ApagarTodo()==1){
		return 1;
	}
	if (ctrl.control == CONTROL_AUTOMATICO)
	        return 0;
	Controlador_InicializarEstimaciones();
	ctrl.control = CONTROL_AUTOMATICO;
	return 0;
}

int Controlador_EncenderBancosAutomatico(uint16_t tension_objetivo){

	if (ctrl.control != CONTROL_AUTOMATICO)return 1;
	if (!puede_operar()) return 1;
	if (tension_objetivo == 0u) return Controlador_ApagarTodo();

	uint8_t orden[CANT_BANCOS]={0};
	uint16_t tension_lograda = 0;

	int bancos_encendidos = Controlador_CalcularCantidadEncendidos(tension_objetivo, orden, &tension_lograda);
	if (bancos_encendidos< 0) return 1;


	uint32_t tension_actual_mV = Controlador_GetTensionSalidaOpamp();

    uint8_t seleccion[CANT_BANCOS] = {0};
    uint8_t cantidad_actual = 0u;
    uint8_t hay_cambio = 0u;
    uint16_t menor_entrada = UINT16_MAX, mayor_entrada = 0u;
    uint16_t menor_salida = UINT16_MAX, mayor_salida = 0u;
    for (int i = 0; i < bancos_encendidos; i++) seleccion[orden[i]] = 1u;

    for (uint8_t b = 0; b < ctrl.cant_bancos; b++) {
        uint8_t activo = ctrl.bancos[b].actual == OFF &&
                         Banco_HayCeldasActualON(&ctrl.bancos[b]);
        cantidad_actual += activo;
        if (activo == seleccion[b]) continue;
        hay_cambio = 1u;
        uint16_t v = tension_estimada[b];
        if (seleccion[b]) {
            if (v < menor_entrada) menor_entrada = v;
            if (v > mayor_entrada) mayor_entrada = v;
        } else {
            if (v < menor_salida) menor_salida = v;
            if (v > mayor_salida) mayor_salida = v;
        }
    }
    if (!hay_cambio) return 0;

    if (cantidad_actual == bancos_encendidos) {
        /* Misma cantidad: cada banco entrante debe mejorar al saliente
         * al menos el margen de balanceo, aunque la suma no cambie. */
        uint16_t preferida = ctrl.modo == MODO_CARGA
            ? menor_salida : menor_entrada;
        uint16_t relegada = ctrl.modo == MODO_CARGA
            ? mayor_entrada : mayor_salida;
        if (preferida <= relegada ||
            (uint32_t)(preferida - relegada) < UMBRAL_BALANCEO) return 0;
    } else if (!Decision_por_umbral(tension_actual_mV, tension_lograda,
                                    UMBRAL_BALANCEO)) {
        return 0;
    }

    if (hubo_cambio_automatico &&
        (uint32_t)(HAL_GetTick() - ultimo_cambio_automatico_ms) <
            INTERVALO_CAMBIO_AUTOMATICO_MS) {
        /* No registrar esta iteracion: reintentar aunque no varie el ADC. */
        return 1;
    }


	for (int b= bancos_encendidos; b< ctrl.cant_bancos;b++){
		if(Controlador_BypassBanco(orden[b])==1) return 1;
	}

	for(int b = 0; b < bancos_encendidos; b++){
		if (Controlador_ActivarCeldasBanco(orden[b]) != 0) return 1;
	}

    ultimo_cambio_automatico_ms = HAL_GetTick();
    hubo_cambio_automatico = 1u;
    cambio_automatico_pendiente = 1u;

	return 0;

}


int Controlador_ApagarModoAutomatico(void){
	if (Controlador_ApagarTodo()==1){
		return 1;
	}
	ctrl.control = CONTROL_MANUAL;
	return 0;

}

int Controlador_SetTensionObjetivo(uint16_t tension)
{
    ctrl.tension_objetivo = tension;
    return 0;
}

int Controlador_DebeIntercambiarBanco(
    uint8_t banco_nuevo,
    uint8_t banco_actual)
{
    if (!verificar_banco(banco_nuevo) || !verificar_banco(banco_actual)) return 0;
    uint16_t v_nuevo = Tension_de_la_celda(
        ctrl.bancos[banco_nuevo].tension_mV,
        Controlador_GetCellNeg(banco_nuevo)
    );

    uint16_t v_actual = Tension_de_la_celda(
        ctrl.bancos[banco_actual].tension_mV,
        Controlador_GetCellNeg(banco_actual)
    );

    /* Intercambiar solo si la tension nueva mejora al menos 50 mV. */
    return v_nuevo > v_actual && Decision_por_umbral(v_actual, v_nuevo, 50u);
}

//---------------------------------------------------------------

int Controlador_SeleccionarMux(uint8_t celda){
	if (BarridoCellNeg_Ocupado()) return 1;
	if (!puede_operar() || celda >= Controlador_GetCantCeldas()) {
	        return 1;
	    }

	Banco_SeleccionarCeldaMux(&ctrl.bancos[0], celda);
	return 0;
}



void Controlador_CargarMediciones(void){
	for (uint8_t i = 0; i < ADC_NODE_COUNT; i++){
		ctrl.mediciones_anteriores[i] = ctrl.mediciones[i];
	}
	adc_get_voltages_mV(ctrl.mediciones,ADC_NODE_COUNT);

	for (uint8_t b = 0; b < ctrl.cant_bancos; b++){
		Banco_CargarMedicion(&ctrl.bancos[b], ctrl.mediciones[ADC_BANCO_1 + b]);
	}
}

uint16_t Controlador_GetMedicion(adc_node_t nodo)
{
    if (nodo >= ADC_NODE_COUNT)
    {
        return 0u;
    }

    return ctrl.mediciones[nodo];
}

uint16_t Controlador_GetTensionSalidaOpamp(void){
	uint16_t total = 0;
	for (int b = 0; b < ctrl.cant_bancos; b++){
		if (ctrl.bancos[b].actual == ON ||
		    !Banco_HayCeldasActualON(&ctrl.bancos[b])) continue;
		total += Controlador_GetTensionBanco(b);
	}
	return total;
}


uint32_t Controlador_GetTensionSalida(void){
	if (ctrl.rl_mohm == 0u) return 0u;
	uint16_t corriente_mA = Controlador_GetCorrienteDescarga();
	return (uint32_t)((uint64_t)ctrl.rl_mohm * corriente_mA / 1000u);
}

uint16_t Controlador_GetTensionBanco(uint8_t banco)
{
    if (!verificar_banco(banco)) return 0u;
    return adc_get_tension_banco_mV(banco);
}

uint16_t Controlador_GetCellNeg(uint8_t banco)
{
    if (!verificar_banco(banco)) return 0u;
    return adc_get_cell_neg_mV(banco);
}


uint16_t Controlador_GetCorrienteDescarga(void)
{
    return adc_get_corriente_descarga_mA();
}


uint16_t Controlador_GetCorrienteCarga(void)
{
    return adc_get_corriente_carga_mA();
}


int Controlador_GetCellNegBarrido(uint8_t banco, uint8_t celda, uint16_t *valor_mV)
{
    if (!verificar_banco(banco) || celda >= ctrl.bancos[banco].cant_celdas)
        return 0;
    return BarridoCellNeg_GetMedicion(banco, celda, valor_mV);
}

uint32_t Controlador_GetAntiguedadBarridoMs(void)
{
    return HAL_GetTick() - BarridoCellNeg_GetActualizacionMs();
}

uint8_t Controlador_HayMediciones(void)
{
    return adc_has_measurements();
}

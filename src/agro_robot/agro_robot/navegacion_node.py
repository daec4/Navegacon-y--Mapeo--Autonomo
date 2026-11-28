import math

import rclpy
from geometry_msgs.msg import Twist
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.task import Future
from std_msgs.msg import String

from agro_robot_interfaces.action import NavegarPlantacion
from agro_robot.control_traccion_node import ControlTraccionNode, FRECUENCIA_CMD


class NavegacionNode(ControlTraccionNode):
    def __init__(self):
        super().__init__()
        self.x = self.y = self.yaw = 0.0
        self.giro_actual = 0.0
        self.meta = None
        self.fin = None
        self.estado = 'ESPERANDO_META'
        self.servidor = ActionServer(
            self,
            NavegarPlantacion,
            '/navegar_plantacion',
            goal_callback=self.validar_meta,
            handle_accepted_callback=self.aceptar_meta,
            execute_callback=self.ejecutar_meta,
            cancel_callback=self.cancelar_meta,
        )
        self.get_logger().info('Acción lista: /navegar_plantacion')

    def validar_meta(self, solicitud):
        valores = (solicitud.target_x, solicitud.target_y, solicitud.velocidad_crucero)
        if self.meta is not None or not all(map(math.isfinite, valores)):
            return GoalResponse.REJECT
        if solicitud.velocidad_crucero < 0:
            return GoalResponse.REJECT
        return GoalResponse.ACCEPT

    def aceptar_meta(self, meta):
        self.meta = meta
        self.fin = Future()
        self.inicio = self.get_clock().now()
        self.distancia_inicial = self.distancia()
        self.obstaculos = self.anomalias_foliares = 0
        self.pausa_hasta = None
        self.estado = 'NAVEGANDO'
        meta.execute()

    async def ejecutar_meta(self, meta):
        resultado = await self.fin
        self.meta = self.fin = None
        return resultado

    def cancelar_meta(self, meta):
        if meta is self.meta and not self.fin.done():
            return CancelResponse.ACCEPT
        return CancelResponse.REJECT

    def distancia(self):
        destino = self.meta.request
        return math.hypot(destino.target_x - self.x, destino.target_y - self.y)

    def detener(self):
        self.v_actual = self.giro_actual = 0.0
        self.pub_cmd.publish(Twist())

    def cb_anomalia(self, mensaje):
        if self.meta is None or self.fin.done():
            return

        self.detener()
        if mensaje.obstaculo_detectado:
            self.obstaculos += 1
            self.estado = 'RECUPERANDO_OBSTACULO'
        else:
            self.anomalias_foliares += 1
            if self.estado != 'RECUPERANDO_OBSTACULO':
                self.estado = 'INSPECCION_FOLIAR'

        ahora = self.get_clock().now().nanoseconds
        self.pausa_hasta = ahora + int(self.p('tiempo_inspeccion') * 1e9)

    def terminar(self, transicion, estado, resumen):
        self.detener()
        self.estado = estado
        transicion()
        resultado = NavegarPlantacion.Result()
        resultado.exito = estado == 'META_ALCANZADA'
        resultado.tiempo_total = (self.get_clock().now() - self.inicio).nanoseconds / 1e9
        resultado.anomalias_detectadas = self.anomalias_foliares
        resultado.resumen = resumen
        self.fin.set_result(resultado)

    def publicar_avance(self, distancia, alcanzada=False):
        feedback = NavegarPlantacion.Feedback()
        feedback.distancia_restante = min(distancia, 3.4e38)
        if alcanzada:
            feedback.porcentaje_avance = 100.0
        elif self.distancia_inicial > 0:
            feedback.porcentaje_avance = max(
                0.0, 100.0 * (1.0 - distancia / self.distancia_inicial)
            )
        feedback.estado_actual = 'META_ALCANZADA' if alcanzada else self.estado
        self.meta.publish_feedback(feedback)

    @staticmethod
    def limitar(valor, limite):
        return max(-limite, min(limite, valor))

    def cb_motores(self):
        if self.meta is None or self.fin.done():
            return
        if self.meta.is_cancel_requested:
            self.terminar(self.meta.canceled, 'CANCELADA', 'Meta cancelada')
            return
        if self.obstaculos > 3:
            self.terminar(self.meta.abort, 'ABORTADA', 'Se agotaron los reintentos')
            return

        distancia = self.distancia()
        if self.pausa_hasta is not None:
            if self.get_clock().now().nanoseconds < self.pausa_hasta:
                self.publicar_avance(distancia)
                return
            self.pausa_hasta = None
            self.estado = 'NAVEGANDO'

        if distancia <= 0.15:
            self.publicar_avance(distancia, alcanzada=True)
            self.terminar(self.meta.succeed, 'META_ALCANZADA', 'Destino alcanzado')
            return

        destino = self.meta.request
        rumbo = math.atan2(destino.target_y - self.y, destino.target_x - self.x)
        error = math.atan2(math.sin(rumbo - self.yaw), math.cos(rumbo - self.yaw))
        giro = self.limitar(self.p('kp_angular') * error, self.p('max_angular_vel'))
        velocidad = self.velocidad_objetivo()
        if destino.velocidad_crucero > 0:
            from agro_robot.control_traccion_node import FACTOR_TERRENO
            factor = FACTOR_TERRENO.get(self.p('tipo_terreno'), 1.0)
            velocidad = min(destino.velocidad_crucero * factor, self.p('max_linear_vel'))

        dt = 1.0 / FRECUENCIA_CMD
        avance = min(velocidad, distancia / dt) if abs(error) < 0.25 else 0.0
        self.v_actual += self.limitar(
            avance - self.v_actual, self.p('max_linear_accel') * dt
        )
        self.giro_actual += self.limitar(
            giro - self.giro_actual, self.p('max_angular_accel') * dt
        )
        comando = Twist()
        comando.linear.x = self.v_actual
        comando.angular.z = self.giro_actual
        self.pub_cmd.publish(comando)

        self.yaw += self.giro_actual * dt
        paso = self.v_actual * dt
        self.x += paso * math.cos(self.yaw)
        self.y += paso * math.sin(self.yaw)
        self.publicar_avance(self.distancia())

    def cb_estado(self):
        texto = f'{self.estado} | posición simulada ({self.x:.2f}, {self.y:.2f})'
        self.pub_estado.publish(String(data=texto))
        self.get_logger().info(texto)


def main(args=None):
    rclpy.init(args=args)
    nodo = NavegacionNode()
    try:
        rclpy.spin(nodo)
    except KeyboardInterrupt:
        pass
    finally:
        if rclpy.ok():
            nodo.detener()
        nodo.servidor.destroy()
        nodo.destroy_node()
        rclpy.try_shutdown()

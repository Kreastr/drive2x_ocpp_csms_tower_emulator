"""
SPDX-License-Identifier: AGPL-3.0-or-later
Copyright (C) 2025 Lappeenrannan-Lahden teknillinen yliopisto LUT
Author: Aleksei Romanenko <aleksei.romanenko@lut.fi>


This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.

Funded by the European Union and UKRI. Views and opinions expressed are however those of the author(s)
only and do not necessarily reflect those of the European Union, CINEA or UKRI. Neither the European
Union nor the granting authority can be held responsible for them.
"""


import asyncio
import json
import logging
from datetime import datetime, timedelta
from logging import getLogger

from beartype import beartype
from cachetools import cached
from ocpp.routing import on
from ocpp.v201 import ChargePoint, call_result, call
from ocpp.v201.datatypes import GetVariableDataType, ComponentType, VariableType, GetVariableResultType, \
    IdTokenInfoType, ChargingProfileType
from ocpp.v201.enums import GetVariableStatusEnumType, Action, RegistrationStatusEnumType, AuthorizationStatusEnumType, \
    ReportBaseEnumType, ResetEnumType, ResetStatusEnumType, ChargingProfileStatusEnumType, DataTransferStatusEnumType
from pydantic import ValidationError
from redis_dict import RedisDict
from typing_extensions import deprecated
from websockets import ConnectionClosedOK

from charge_point_fsm_enums import ChargePointFSMState, ChargePointFSMEvent
from ocpp_models.vendor.ambibox import NotifyEVChargingNeeds, ControlMode
from server.transaction_manager.tx_fsm import TxFSMServer

from util.db import get_default_redis
from server.charge_point_model import get_charge_point_fsm
from server.data import ChargePointContext, EvseStatus
from server.data.tx_manager_context import TxManagerContext
from tx_manager_fsm_enums import TxManagerFSMEvent
from util import get_time_str, any_of, time_based_id, broadcast_to, log_async_call, get_app_args

from server.ui.nicegui import gui_info
from util.types import *
from server.ui.ui_manager import UIManagerFSMType

from typing import Any, Optional

from server.callable_interface import CallableInterface

import traceback

from drive2x_sca_interfaces import AbsolutePowerRange

logger = getLogger(__name__)
logger.setLevel(logging.DEBUG)

logging.lastResort.setFormatter(logging.Formatter(fmt="[%(asctime)s] [%(levelname)s] [%(module)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))

@cached(cache={})
def get_redis_caches_cp():
    redis = get_default_redis()
    session_pins = RedisDict("ocpp_server-session-pins-", expire=30, redis=redis)
    boot_notification_cache = RedisDict("ocpp_server-boot-notifications-cache", redis=redis)
    status_notification_cache = RedisDict("ocpp_server-status-notifications-cache", redis=redis)

    return session_pins, boot_notification_cache, status_notification_cache

@deprecated("Does nothing. Setpoint clamping is now handled by clients")
def clamp_setpoint(evse: EvseStatus):
    pass


class RejectedByProxy(Exception):
    pass


@beartype
class OCPPServerHandler(CallableInterface, ChargePoint):

    async def get_proxy_logs(self, after=1, recent=False):
        MAX_REQUESTS = 100
        logs = []
        if recent:
            after = self._recent_log_counter

        for i in range(MAX_REQUESTS):
            result = await self.call_downstream_payload(
                call.DataTransfer(
                    vendor_id="LUT University",
                    message_id="GetProxyLogs",
                    data=str(after),
                ),
                suppress=False,
            )

            if result.status != "Accepted":
                raise RejectedByProxy()

            if isinstance(result.data, str):
                new_data = json.loads(result.data)
            else:
                new_data = result.data

            if len(new_data["logs"]) == 0:
                break
            logs.extend(new_data["logs"])
            after = int(new_data["up_to"]) + 1
        if recent:
            self._recent_log_counter = after
        return logs, after

    def is_connected_to_ocpp_upstream(self) -> bool:
        raise NotImplemented("OCPPServerHandler does not yet support upstream/downstream logic")

    def is_connected_to_ocpp_downstream(self) -> bool:
        raise NotImplemented("OCPPServerHandler does not yet support upstream/downstream logic")

    def __init__(self, *vargs, **kwargs):
        super().__init__(*vargs, **kwargs)
        self._recent_log_counter : int = 1
        self.ev_charging_needs : dict[int, NotifyEVChargingNeeds] = dict()
        self.events = []
        self.onl_task = asyncio.create_task(self.online_status_task())
        self.fsm = get_charge_point_fsm(ChargePointContext())
        self.fsm.fsm_name = f"CP <{self.id}>"
        # True by construction. Assigned in super
        self.fsm.context : ChargePointContext

        self.fw_version = "Unknown FW version"

        self.fsm.on(ChargePointFSMState.created.on_exit, self.connect_and_request_id)
        self.fsm.on(ChargePointFSMState.identified.on_enter, self.try_cached_boot_notification)
        self.fsm.on(ChargePointFSMState.identified.on_enter, self.start_boot_timeout)
        self.fsm.on(ChargePointFSMState.failing.on_enter, self.try_reboot_peer)
        self.fsm.on(ChargePointFSMState.failed.on_enter, self.close_connection)
        self.fsm.on(ChargePointFSMState.closing.on_enter, self.close_connection)
        self.fsm.on(ChargePointFSMState.booted.on_enter, self.add_to_ui)
        self.fsm.on(ChargePointFSMState.booted.on_enter, self.set_online)
        self.fsm.on(ChargePointFSMState.force_booted.on_enter, self.add_to_ui)
        self.fsm.on(ChargePointFSMState.force_booted.on_enter, self.set_online)
        self.fsm.on(ChargePointFSMState.force_booted.on_enter, self.try_cached_status_notifications)

    @log_async_call(logger.warning)
    async def call_downstream_payload(
        self, payload, suppress=True, unique_id=None, skip_schema_validation=False
    ):
        return await self.call(payload, suppress, unique_id, skip_schema_validation)

    async def set_online(self, *vargs):
        self.fsm.context.timeout = datetime.now() + timedelta(seconds=30)
        self.fsm.context.online = True

    async def start_boot_timeout(self, *vargs):
        await asyncio.sleep(15)
        await self.fsm.handle(ChargePointFSMEvent.on_boot_timeout)

    async def try_cached_boot_notification(self, *vargs):
        session_pins, boot_notification_cache, status_notification_cache = get_redis_caches_cp()
        if self.fsm.context.id in boot_notification_cache:
            self.fsm.context.boot_notifications.append( boot_notification_cache[self.fsm.context.id] )
            await self.fsm.handle(ChargePointFSMEvent.on_cached_boot_notification)
            await self.try_cached_status_notifications()
        elif self.id in boot_notification_cache:
            self.fsm.context.boot_notifications.append( boot_notification_cache[self.id] )
            await self.fsm.handle(ChargePointFSMEvent.on_cached_boot_notification)
            await self.try_cached_status_notifications()
        else:
            if self.has_icl_v16_hacks():
                await self.fsm.handle(ChargePointFSMEvent.on_missing_boot_notification)
                await self.try_cached_status_notifications()

    async def try_cached_status_notifications(self, *vargs):
        session_pins, boot_notification_cache, status_notification_cache = get_redis_caches_cp()
        if self.fsm.context.id in status_notification_cache:
            for _, notification in status_notification_cache[self.fsm.context.id].items():
                await self.handle_status_notification_inner(EvseStatus.model_validate(json.loads(notification)))

    async def add_to_ui(self, *vargs):
        assert  self.fsm.context.id != "provisional"
        charge_points[self.fsm.context.id] = self
        await self.ui_effects_on_connected()

    async def connect_and_request_id(self, *vargs):
        start_task = asyncio.create_task(self.start())
        await self.request_serial_bg()
        await start_task

    async def request_serial_bg(self, **kwargs):
        await asyncio.sleep(3)  # toDo fix with wait for connection
        try:
            result: call_result.GetVariables | None = await self.call_downstream_payload(
                call.GetVariables([GetVariableDataType(component=ComponentType(name="ChargingStation"),
                                                       variable=VariableType(name="SerialNumber"))]))
        except TimeoutError:
            logger.error(f"Client timed out")
            result = None
        except ConnectionClosedOK:
            logger.error(f"Client ConnectionClosedOK")
            result = None
            raise

        if result is None:
            await self.fsm.handle(ChargePointFSMEvent.on_serial_number_not_obtained)
            return

        result.get_variable_result = list(map(lambda x: GetVariableResultType(**x), result.get_variable_result))
        self.log_event(f"Charger S/N variable {result=}")

        if result.get_variable_result[0].attribute_status != GetVariableStatusEnumType.accepted:
            self.log_event("Failed to read CP serial number. Refusing to operate.")
            #await self.close_connection()
            await self.fsm.handle(ChargePointFSMEvent.on_serial_number_not_obtained)
            return

        self.fsm.context.id = result.get_variable_result[0].attribute_value
        self.id = result.get_variable_result[0].attribute_value
        self.fsm.fsm_name = f"CP <{self.id}>"
        charge_points[self.fsm.context.id] = self
        if self.fsm.context.id is None:
            await self.fsm.handle(ChargePointFSMEvent.on_serial_number_not_obtained)
            return
        await self.fsm.handle(ChargePointFSMEvent.on_serial_number_obtained)

    async def ui_effects_on_connected(self):
        from server.ui import CPCard
        await broadcast_to(app=gui_info.app,
                           kind=CPCard,
                           marker=self.fsm.context.id,
                           op=lambda x: x.delete(),
                           page="/")

        def add_card(grid):
            with grid:
                CPCard(self).mark(self.fsm.context.id)

        await broadcast_to(app=gui_info.app,
                           kind=gui_info.ui.row,
                           marker="cp_card_container",
                           op=add_card,
                           page="/")

    async def online_status_task(self):
        periodic_log_poll = 0
        while not self.fsm.context.shutdown:
            await asyncio.sleep(1)
            try:
                if self.fsm.context.timeout < datetime.now():
                    self.fsm.context.online = False
            except:
                self.fsm.context.online = False
            for k,v in self.fsm.context.transaction_fsms.items():
                await v.loop()
            periodic_log_poll += 1
            if periodic_log_poll > 300:
                logs, after = await self.get_proxy_logs(recent=True)
                periodic_log_poll = 0
                logger.info(f"Proxy logs since {after=} {logs=}")
                
            await self.fsm.loop()

    @on(Action.notify_event)
    async def on_notify_event(self, **data):
        self.log_event(("notify_event", data))
        return call_result.NotifyEvent()

    @on(Action.boot_notification)
    async def on_boot_notification(self,  charging_station, reason, *vargs, **kwargs):
        session_pins, boot_notification_cache, status_notification_cache = get_redis_caches_cp()
        self.log_event(("boot_notification", (charging_station, reason, vargs, kwargs)))
        self.fsm.context.boot_notifications.append( (charging_station, reason, vargs, kwargs) )

        if "firmware_version" in charging_station:
            self.fw_version = charging_station["firmware_version"]

        if "serial_number" in charging_station:
            self.id = charging_station["serial_number"]
            self.fsm.context.id = charging_station["serial_number"]
        else:
            self.fsm.context.id = self.id
        self.fsm.fsm_name = f"CP <{self.id}>"
        boot_notification_cache[self.id] = (charging_station, reason, vargs, kwargs)
        boot_notification_cache[self.fsm.context.id] = (charging_station, reason, vargs, kwargs)

        logger.warning(f"id={self.fsm.context.id} boot_notification {charging_station=} {reason=} {vargs=} {kwargs=}")

        if self.fsm.current_state == ChargePointFSMState.unknown and "serial_number" not in charging_station:
            await self.fsm.handle(ChargePointFSMEvent.on_serial_number_not_obtained)
            return call_result.BootNotification(
                current_time=get_time_str(),
                interval=60,
                status=RegistrationStatusEnumType.rejected
            )

        if self.fsm.current_state not in [ChargePointFSMState.unknown,
                                          ChargePointFSMState.identified]:
            #await self.fsm.handle(ChargePointFSMEvent.on_serial_number_not_obtained)
            #if self.fsm.context.id in boot_notification_cache:
            #    del boot_notification_cache[self.fsm.context.id]
            await self.fsm.handle(ChargePointFSMEvent.on_boot_notification)
            return call_result.BootNotification(
                current_time=get_time_str(),
                interval=60,
                status=RegistrationStatusEnumType.rejected
            )

        await self.fsm.handle(ChargePointFSMEvent.on_boot_notification)
        return call_result.BootNotification(
            current_time=get_time_str(),
            interval=10,
            status=RegistrationStatusEnumType.accepted
        )

    @on(Action.status_notification)
    async def on_status_notification(self, **status_data):
        session_pins, boot_notification_cache, status_notification_cache = get_redis_caches_cp()
        self.log_event(("status_notification", status_data))
        logger.warning(f"id={self.fsm.context.id} on_status_notification {status_data=}")
        conn_status = EvseStatus(**status_data)

        if self.fsm.context.id not in status_notification_cache:
            status_data = dict()
        else:
            status_data = status_notification_cache[self.fsm.context.id]

        if self.id in status_notification_cache:
            status_data.update(status_notification_cache[self.id])

        status_data.update({conn_status.evse_id: conn_status.model_dump_json()})
        status_notification_cache[self.fsm.context.id] = status_data
        status_notification_cache[self.id] = status_data
        
        await self.handle_status_notification_inner(conn_status)
        return call_result.StatusNotification()



    async def handle_status_notification_inner(self, conn_status):
        if self.fsm.current_state in [ChargePointFSMState.identified,
                                      ChargePointFSMState.booted,
                                      ChargePointFSMState.force_booted,
                                      ChargePointFSMState.running_transaction,
                                      ChargePointFSMState.closing]:

            tx_fsm = await self._ensure_tx_fsm_exists(self.id,
                                                      conn_status.evse_id)

            tx_fsm.context.evse.connector_status = conn_status.connector_status
            tx_fsm.context.evse.evse_id = conn_status.evse_id
            tx_fsm.context.evse.connector_id = conn_status.connector_id

            #await tx_fsm.try_restore_fsm(self.get_charge_point_id()+"-"+str(tx_fsm.context.evse.evse_id))

            logger.warning(" tx_fsm.loop")
            await tx_fsm.loop()

            # if conn_status.connector_status == "Occupied":
            #    await tx_fsm.handle(TxManagerFSMEvent.on_start_tx_event)

            self.fsm.context.transaction_fsms[
                    conn_status.evse_id].context.evse.connector_status = conn_status.connector_status

    async def _ensure_tx_fsm_exists(self, cp_id : str, evse_id : EVSEId) -> TxFSMServer:
        from server.ui import CPCard
        if evse_id not in self.fsm.context.transaction_fsms:
            tx_fsm = TxFSMServer(cp_id, evse_id)
            await tx_fsm.try_restore_fsm()
            self.fsm.context.transaction_fsms[evse_id] = tx_fsm

            tx_fsm.context.cp_interface = self

            async def deferred_cp_card_setup(x, _evse_id=evse_id):
                await x.on_new_evse(_evse_id)

            await broadcast_to(app=gui_info.app,
                               op=deferred_cp_card_setup,
                               page="/",
                               kind=CPCard, marker=self.fsm.context.id)
        return self.fsm.context.transaction_fsms[evse_id]

    @on(Action.heartbeat)
    async def on_heartbeat(self, **data):
        self.log_event(("heartbeat", data))
        logger.warning(f"id={self.fsm.context.id} on_heartbeat {data=}")
        await self.set_online()
        return call_result.Heartbeat(
            current_time=get_time_str()
        )

    @on(Action.meter_values)
    async def on_meter_values(self, evse_id : int, meter_value : list[dict], **data):
        self.log_event(("meter_values", (evse_id, meter_value, data)))
        logger.error(f"id={self.fsm.context.id} on_meter_values {evse_id=} {meter_value=}")
        try:
            for v in meter_value:
                # ToDo handle real timestamp
                #ts = dateutil.parser.parse(v["timestamp"])
                for sv in  v["sampled_value"]:
                    evse : EvseStatus = self.fsm.context.transaction_fsms[evse_id].context.evse
                    self.fsm.context.transaction_fsms[evse_id].fsm_name = f"EVSE <{self.id}:{evse_id}>"
                    evse.evse_id = EVSEId(evse_id)
                    if "measurand" in sv:
                        if sv["measurand"] == "SoC":
                            evse.connector_status = "Occupied"
                            evse.last_report_soc_percent = sv["value"]
                            evse.last_report_time = datetime.now()
                            await self.fsm.context.transaction_fsms[evse_id].handle_as_deferred(TxManagerFSMEvent.on_soc_info_updated_event)
                        if sv["measurand"] == "Power.Active.Import":
                            if "unit_of_measure" in sv:
                                power_unit = sv["unit_of_measure"]["unit"]
                                if power_unit == "W":
                                    evse.last_reported_power = sv["value"]/1000.0
                                elif power_unit == "kW":
                                    evse.last_reported_power = sv["value"]
                                else:
                                    logger.warning(f"Unexpected unit of Power.Active.Import measurand {power_unit=}")
                                    evse.last_reported_power = 0
                            else:
                                logger.warning(f"No unit in meter value {sv=}. Assumed kW")
                                evse.last_reported_power = sv["value"]/1000.0
                    logger.error(f"post meter values {evse=} {sv=}")
        except:
            logger.error(f"{traceback.format_exc()=}")
        finally:
            return call_result.MeterValues(
            )

    @on(Action.authorize)
    async def on_authorize(self, **data):
        self.log_event(("authorize", data))
        logger.warning(f"id={self.fsm.context.id} on_authorize {data=}")
        return call_result.Authorize(id_token_info=IdTokenInfoType(status=AuthorizationStatusEnumType.accepted))

    @on(Action.transaction_event)
    async def on_transaction_event(self, **data):
        self.log_event(("transaction_event", data))
        logger.warning(f"id={self.fsm.context.id} on_transaction_event {data=}")

        if any_of(lambda: "event_type" not in data,
                  lambda: "transaction_info" not in data,
                  lambda: "transaction_id" not in data["transaction_info"]
                  ):
            return call_result.TransactionEvent()

        reported_tx_id = TransactionId(data["transaction_info"]["transaction_id"])

        if any_of(lambda: "evse" not in data,
                  lambda: "id" not in data["evse"]):
            logger.info("EVSE ID not in event details. Looking up from tx_fsms.")
            evse_id = None
            for evse_id_fsm, tx_fsm in self.fsm.context.transaction_fsms.items():
                logger.info(f"Candidate {evse_id_fsm=} {tx_fsm.context=} {tx_fsm.fsm_name=} {id(tx_fsm.context)=}")
                if tx_fsm.context.tx_id == reported_tx_id:
                    logger.info(f"EVSE ID matches {evse_id_fsm}.")
                    evse_id = evse_id_fsm
                    break
            if evse_id is None:
                logger.error(f"EVSE ID match not found for {reported_tx_id=} .")
                return call_result.TransactionEvent()
        else: 
            evse_id = EVSEId(data["evse"]["id"])

        tx_fsm = await self._ensure_tx_fsm_exists(self.id, evse_id)

        event_type = data["event_type"]

        logger.info(f" TX EVENT {event_type=} {evse_id} {reported_tx_id=} {tx_fsm.context.tx_id=}")

        tx_fsm.context : TxManagerContext
            
        if event_type == "Started":
            tx_fsm.context.tx_id = reported_tx_id
            tx_fsm.fsm_name = f"EVSE <{self.id}:{evse_id}@{reported_tx_id}>"
            # await tx_fsm.handle(TxManagerFSMEvent.on_start_tx_event)
            logger.info(f" TX START {reported_tx_id=} {tx_fsm.context.tx_id=} {tx_fsm.fsm_name=} {tx_fsm.context=} {id(tx_fsm.context)=}")
            await tx_fsm.handle(TxManagerFSMEvent.on_tx_update_event)

        if event_type == "Updated":
            logger.info(f" TX UPDATE {reported_tx_id=} {tx_fsm.context.tx_id=}")
            await tx_fsm.handle(TxManagerFSMEvent.on_tx_update_event)

        if event_type == "Ended": 
            if tx_fsm.context.tx_id is None:
                logger.warning(f" TX END but we have no transaction.")
            else:
                logger.info(f" TX END {reported_tx_id=} {tx_fsm.context.tx_id=}")
                tx_fsm.context.tx_id = None
                await tx_fsm.handle(TxManagerFSMEvent.on_end_tx_event)

        response = dict()
        if "id_token_info" in data:
            response.update(dict(id_token_info=IdTokenInfoType(status=AuthorizationStatusEnumType.accepted)))
        #self.tx_status
        return call_result.TransactionEvent(**response)

        #return call_result.TransactionEvent()

    @on(Action.notify_report)
    async def on_notify_report(self, **report_data):
        self.log_event(("notify_report", report_data))
        logger.warning(f"id={self.fsm.context.id} on_notify_report {report_data=}")
        try:
            for record in report_data["report_data"]:
                cmp = record["component"]["name"]
                var = record["variable"]["name"]
                self.fsm.context.components[cmp].variables[var] = record
            self.fsm.context.report_datetime = report_data["generated_at"]
        finally:   
            return call_result.NotifyReport()

    @on(Action.data_transfer)
    async def on_data_transfer(self, **request_data):
        self.log_event(("on_data_transfer", request_data))
        logger.warning(f"id={self.fsm.context.id} on_data_transfer {request_data=}")
        if "vendor_id" not in request_data:
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        if "message_id" not in request_data:
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        if request_data["vendor_id"] != "Ambibox":
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        if request_data["message_id"] != "NotifyEVChargingNeeds":
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        if "data" not in request_data:
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        try:
            data = request_data["data"]
            if type(data) is str:
                try:
                    data = json.loads(data)
                except json.JSONDecodeError:
                    logger.exception(f"id={self.fsm.context.id} on_data_transfer str->JSON coercion failed")
                    return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
            if type(data) is not dict:
                logger.error(f"id={self.fsm.context.id} on_data_transfer validation failed {type(data)=} after dict coercion")
                return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
            request = NotifyEVChargingNeeds.model_validate(data)
        except ValidationError as err:
            logger.error(f"id={self.fsm.context.id} on_data_transfer validation failed {err=}")
            return call_result.DataTransfer(status=DataTransferStatusEnumType.rejected)
        self.ev_charging_needs[request.evse_id] = request
        return call_result.DataTransfer(status=DataTransferStatusEnumType.accepted)

    def log_event(self, event_data):
        self.events.append(event_data)

    async def request_full_report(self, *vargs):
        result = await self.call_downstream_payload(
            call.GetBaseReport(request_id=time_based_id(),
                               report_base=ReportBaseEnumType.full_inventory))
        logging.warning(f"request_full_report {result=}")

    async def try_reboot_peer(self, *vargs):
        session_pins, boot_notification_cache, status_notification_cache = get_redis_caches_cp()
        if self.fsm.context.id in boot_notification_cache:
            del boot_notification_cache[self.fsm.context.id]
        if self.fsm.context.id in status_notification_cache:
            del status_notification_cache[self.fsm.context.id]
        response : call_result.Reset | None = await self.call_downstream_payload(call.Reset(type=ResetEnumType.immediate))
        if response is None:
            await self.fsm.handle(ChargePointFSMEvent.on_reset_rejected)
            return

        if response.status == ResetStatusEnumType.accepted:
            await self.fsm.handle(ChargePointFSMEvent.on_reset_accepted)
        else:
            await self.fsm.handle(ChargePointFSMEvent.on_reset_rejected)

    async def close_connection(self, *vargs):
        self.fsm.context.shutdown = True
        self.fsm.context.online = False
        await self._connection.close()
        await self.onl_task

    async def do_clear_fault(self, evse_id : EVSEId):
        await self.fsm.context.transaction_fsms[evse_id].handle(TxManagerFSMEvent.on_clear_fault)

    async def do_set_charging_profile(self, evse_id: EVSEId, charging_profile : ChargingProfileType) -> bool:
        result : call_result.SetChargingProfile = await self.call_downstream_payload(call.SetChargingProfile(evse_id=evse_id,
                                                                                                             charging_profile=charging_profile))
        return result.status == ChargingProfileStatusEnumType.accepted

    async def do_remote_stop(self, evse_id : EVSEId):
        await self.fsm.context.transaction_fsms[evse_id].handle(TxManagerFSMEvent.on_deauthorized)
    
    async def do_remote_start(self, evse_id : EVSEId):
        await self.fsm.context.transaction_fsms[evse_id].handle(TxManagerFSMEvent.on_authorized_by_app)

    def get_evse(self, evse_id : EVSEId):
        return self.fsm.context.transaction_fsms[evse_id].context.evse

    async def do_increase_setpoint(self, evse_id : EVSEId):
        logger.warning(f"Increased setpoint")
        if -get_app_args().upkeep_power <= self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint <= 0:
            self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint = get_app_args().upkeep_power
        else:
            self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint += 200
        
        logger.warning(f"Increased setpoint to {self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint}")

    async def do_decrease_setpoint(self, evse_id : EVSEId):
        logger.warning(f"Decreased setpoint")
        if 0 <= self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint <= get_app_args().upkeep_power:
            self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint = -get_app_args().upkeep_power
        else:
            self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint -= 200
        
        logger.warning(f"Decreased setpoint to {self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint}")

    async def force_setpoint_update(self, evse_id : EVSEId):
        new_setpoint = self.fsm.context.transaction_fsms[evse_id].context.evse.next_setpoint
        logger.warning(f"Forced setpoint update {evse_id=} {new_setpoint=}")
        await self.fsm.context.transaction_fsms[evse_id].handle(TxManagerFSMEvent.on_setpoint_apply_mark)

    def has_icl_v16_hacks(self):
        return self.id.startswith("Latiniki")

    def get_charge_point_id(self) -> str:
        return self.id

    def get_ev_charging_details(self, evse_id : EVSEId):
        usable_capacity = 70
        power_limit_charge : Optional[AbsolutePowerRange] = None
        power_limit_discharge : Optional[AbsolutePowerRange] = None
        if evse_id in self.ev_charging_needs:
            data : NotifyEVChargingNeeds = self.ev_charging_needs[evse_id]
            if data.charging_needs.control_mode == ControlMode.Scheduled:
                power_limit_discharge = AbsolutePowerRange(minimal=0, maximal=0)
            elif data.charging_needs.control_mode == ControlMode.Dynamic:
                evparams = data.charging_needs.v2x_charging_parameters
                power_limit_discharge = AbsolutePowerRange(minimal=abs(evparams.min_discharge_power or 0.0),
                                                           maximal=abs(evparams.max_discharge_power or 0.0))
                power_limit_charge = AbsolutePowerRange(minimal=abs(evparams.min_charge_power or 0.0),
                                                        maximal=abs(evparams.max_charge_power or 0.0))
                if evparams.ev_min_energy_request is not None and evparams.ev_max_energy_request is not None:
                    full_capacity = abs(evparams.ev_max_energy_request) + abs(evparams.ev_min_energy_request)
                    current_soc = (abs(evparams.ev_min_energy_request) * 100.0) / full_capacity
                else:
                    # Forced bi-di mode detected. Car is not discharge compatible  
                    power_limit_discharge = AbsolutePowerRange(minimal=0.0, maximal=0.0)
                if evparams.ev_min_v2x_energy_request is not None and evparams.ev_max_v2x_energy_request is not None:

                    usable_capacity = abs(evparams.ev_max_v2x_energy_request) + abs(evparams.ev_min_v2x_energy_request)
                    v2x_soc = (abs(evparams.ev_min_v2x_energy_request) * 100.0) / usable_capacity
                else:
                    # Forced bi-di mode detected. Car is not discharge compatible  
                    power_limit_discharge = AbsolutePowerRange(minimal=0.0, maximal=0.0)
        return usable_capacity, power_limit_charge, power_limit_discharge

charge_points : dict[ChargePointId, OCPPServerHandler] = dict()
ui_pages : dict[ChargePointId, UIManagerFSMType] = dict()
charge_point_cards : dict[ChargePointId, Any] = dict()

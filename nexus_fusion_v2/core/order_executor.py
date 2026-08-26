"""
涅克萨斯融合交易系统 - 订单执行器
下单、止损、保本单、分批止盈的订单执行
"""

import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional

logger = logging.getLogger(__name__)


class OrderType(Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP_MARKET = "stop_market"
    STOP_LIMIT = "stop_limit"


class OrderSide(Enum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(Enum):
    PENDING = "pending"
    OPEN = "open"
    CLOSED = "closed"
    CANCELED = "canceled"
    REJECTED = "rejected"
    FILLED = "filled"


@dataclass
class Order:
    """订单"""
    id: str
    symbol: str
    order_type: OrderType
    side: OrderSide
    amount: float
    price: Optional[float] = None
    stop_price: Optional[float] = None
    status: OrderStatus = OrderStatus.PENDING
    filled: float = 0.0
    avg_price: float = 0.0
    timestamp: int = 0
    reduce_only: bool = False
    leverage: int = 1

    def __post_init__(self):
        if self.timestamp == 0:
            self.timestamp = int(time.time() * 1000)


@dataclass
class OrderResult:
    """订单执行结果"""
    success: bool
    order: Optional[Order] = None
    error: str = ""
    details: str = ""


class OrderExecutor:
    """
    订单执行器
    负责：下单、止损、保本单、分批止盈
    """

    def __init__(self, config: dict, exchange=None):
        self.config = config
        self._exchange = exchange
        self._order_counter = 0
        self._active_orders: dict[str, Order] = {}

    def set_exchange(self, exchange):
        """设置交易所连接"""
        self._exchange = exchange

    def _generate_order_id(self) -> str:
        """生成订单 ID"""
        self._order_counter += 1
        return f"nexus_{int(time.time())}_{self._order_counter}"

    async def place_market_order(self, symbol: str, side: OrderSide, amount: float,
                                  leverage: int = 1, reduce_only: bool = False) -> OrderResult:
        """
        市价单入场

        Args:
            symbol: 交易对
            side: BUY / SELL
            amount: 数量 (合约张数)
            leverage: 杠杆倍数
            reduce_only: 是否只减仓

        Returns:
            OrderResult
        """
        order = Order(
            id=self._generate_order_id(),
            symbol=symbol,
            order_type=OrderType.MARKET,
            side=side,
            amount=amount,
            leverage=leverage,
            reduce_only=reduce_only,
        )

        if self._exchange:
            try:
                # 设置杠杆
                await self._exchange.set_leverage(leverage, symbol)
                # 下单
                raw = await self._exchange.create_order(
                    symbol=symbol,
                    type="market",
                    side=side.value,
                    amount=amount,
                    params={"reduceOnly": reduce_only},
                )
                order.filled = raw.get("filled", amount)
                order.avg_price = raw.get("average", raw.get("price", 0))
                order.status = OrderStatus.FILLED
                logger.info(f"市价单已成交: {symbol} {side.value} {amount}张 @ {order.avg_price}")
            except Exception as e:
                logger.error(f"市价单失败: {e}")
                return OrderResult(success=False, error=str(e))
        else:
            # 模拟模式
            order.status = OrderStatus.FILLED
            order.avg_price = 50000.0 if "BTC" in symbol else 3000.0
            order.filled = amount
            logger.info(f"[模拟] 市价单已成交: {symbol} {side.value} {amount}张")

        self._active_orders[order.id] = order
        return OrderResult(success=True, order=order, details=f"市价入场 {symbol} {amount}张")

    async def place_stop_loss(self, symbol: str, side: OrderSide, amount: float,
                               stop_price: float, reduce_only: bool = True) -> OrderResult:
        """
        止损单

        Args:
            symbol: 交易对
            side: SELL (做多止损) / BUY (做空止损)
            amount: 数量
            stop_price: 触发价格
            reduce_only: 只减仓

        Returns:
            OrderResult
        """
        order = Order(
            id=self._generate_order_id(),
            symbol=symbol,
            order_type=OrderType.STOP_MARKET,
            side=side,
            amount=amount,
            stop_price=stop_price,
            reduce_only=reduce_only,
        )

        if self._exchange:
            try:
                raw = await self._exchange.create_order(
                    symbol=symbol,
                    type="stop_market",
                    side=side.value,
                    amount=amount,
                    params={
                        "stopPrice": stop_price,
                        "reduceOnly": reduce_only,
                    },
                )
                order.status = OrderStatus.OPEN
                logger.info(f"止损单已挂: {symbol} {side.value} 触发价={stop_price}")
            except Exception as e:
                logger.error(f"止损单挂单失败: {e}")
                return OrderResult(success=False, error=str(e))
        else:
            order.status = OrderStatus.OPEN
            logger.info(f"[模拟] 止损单已挂: {symbol} {side.value} 触发价={stop_price}")

        self._active_orders[order.id] = order
        return OrderResult(success=True, order=order, details=f"止损单 {symbol} 触发价={stop_price}")

    async def move_stop_loss(self, order_id: str, new_stop_price: float) -> OrderResult:
        """
        移动止损 (保本单)

        Args:
            order_id: 原止损单ID
            new_stop_price: 新止损价

        Returns:
            OrderResult
        """
        old_order = self._active_orders.get(order_id)
        if old_order is None:
            return OrderResult(success=False, error="止损单不存在")

        if self._exchange:
            try:
                # 取消旧止损单
                await self._exchange.cancel_order(order_id, old_order.symbol)
                # 挂新止损单
                raw = await self._exchange.create_order(
                    symbol=old_order.symbol,
                    type="stop_market",
                    side=old_order.side,
                    amount=old_order.amount,
                    params={
                        "stopPrice": new_stop_price,
                        "reduceOnly": old_order.reduce_only,
                    },
                )
                old_order.status = OrderStatus.CANCELED
                new_order = Order(
                    id=self._generate_order_id(),
                    symbol=old_order.symbol,
                    order_type=OrderType.STOP_MARKET,
                    side=old_order.side,
                    amount=old_order.amount,
                    stop_price=new_stop_price,
                    reduce_only=old_order.reduce_only,
                    status=OrderStatus.OPEN,
                )
                self._active_orders[new_order.id] = new_order
                logger.info(f"保本单移动: {old_order.symbol} {old_order.stop_price} → {new_stop_price}")
            except Exception as e:
                logger.error(f"移动止损失败: {e}")
                return OrderResult(success=False, error=str(e))
        else:
            old_order.stop_price = new_stop_price
            logger.info(f"[模拟] 保本单移动: {old_order.symbol} → {new_stop_price}")

        return OrderResult(
            success=True,
            details=f"保本单已移动至 {new_stop_price}",
        )

    async def partial_close(self, symbol: str, side: OrderSide, amount: float,
                              close_ratio: float, reduce_only: bool = True) -> OrderResult:
        """
        分批止盈

        Args:
            symbol: 交易对
            side: 平仓方向
            amount: 总持仓数量
            close_ratio: 平仓比例
            reduce_only: 只减仓

        Returns:
            OrderResult
        """
        close_amount = amount * close_ratio

        if self._exchange:
            try:
                raw = await self._exchange.create_order(
                    symbol=symbol,
                    type="market",
                    side=side.value,
                    amount=close_amount,
                    params={"reduceOnly": reduce_only},
                )
                logger.info(f"分批止盈: {symbol} 平仓{close_ratio:.0%}={close_amount}张")
            except Exception as e:
                logger.error(f"分批止盈失败: {e}")
                return OrderResult(success=False, error=str(e))
        else:
            logger.info(f"[模拟] 分批止盈: {symbol} 平仓{close_ratio:.0%}={close_amount}张")

        return OrderResult(
            success=True,
            details=f"分批止盈 {symbol} {close_ratio:.0%}={close_amount}张",
        )

    async def close_position(self, symbol: str, side: OrderSide, amount: float) -> OrderResult:
        """
        全部平仓

        Args:
            symbol: 交易对
            side: 平仓方向
            amount: 数量

        Returns:
            OrderResult
        """
        if self._exchange:
            try:
                raw = await self._exchange.create_order(
                    symbol=symbol,
                    type="market",
                    side=side.value,
                    amount=amount,
                    params={"reduceOnly": True},
                )
                logger.info(f"全部平仓: {symbol} {amount}张")
            except Exception as e:
                logger.error(f"平仓失败: {e}")
                return OrderResult(success=False, error=str(e))
        else:
            logger.info(f"[模拟] 全部平仓: {symbol} {amount}张")

        return OrderResult(success=True, details=f"全部平仓 {symbol} {amount}张")

    async def cancel_all_orders(self, symbol: str = None):
        """取消所有挂单"""
        if self._exchange:
            try:
                if symbol:
                    await self._exchange.cancel_all_orders(symbol)
                else:
                    for sym in set(o.symbol for o in self._active_orders.values()):
                        await self._exchange.cancel_all_orders(sym)
                logger.info(f"已取消所有挂单")
            except Exception as e:
                logger.error(f"取消挂单失败: {e}")

    def get_active_orders(self) -> list[Order]:
        """获取所有活跃订单"""
        return [o for o in self._active_orders.values() if o.status == OrderStatus.OPEN]
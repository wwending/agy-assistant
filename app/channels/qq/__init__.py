"""Native QQ Official Bot v2 transport."""

from .auth import QQAuthError, QQTokenManager
from .channel import QQChannel
from .gateway import QQGatewayClient, QQGatewayError, QQGatewayStatus
from .manager import QQChannelManager
from .message_store import QQMessageContextStore, QQMessageRecord
from .onboarding import QQOnboardingError, QQOnboardingService, render_qr_svg
from .pairing import QQPairingManager
from .runtime_store import QQEffectiveConfig, QQRuntimeStore, mask_secret
from .sender import QQMessageSender, QQSendError

__all__ = [
    "QQAuthError",
    "QQChannel",
    "QQChannelManager",
    "QQEffectiveConfig",
    "QQGatewayClient",
    "QQGatewayError",
    "QQGatewayStatus",
    "QQMessageContextStore",
    "QQMessageRecord",
    "QQMessageSender",
    "QQOnboardingError",
    "QQOnboardingService",
    "QQPairingManager",
    "QQRuntimeStore",
    "QQSendError",
    "QQTokenManager",
    "mask_secret",
    "render_qr_svg",
]

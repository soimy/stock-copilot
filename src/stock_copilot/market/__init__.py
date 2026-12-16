"""Four-dimensional A-share & ETF market intelligence package (zero API key required)."""

from .dossier import MarketDossierService, classify_asset_type

__all__ = ["MarketDossierService", "classify_asset_type"]

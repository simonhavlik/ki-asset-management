import logging
from typing import Optional

from .llm_provider import active_provider, complete

logger = logging.getLogger(__name__)

def classify_stock(company_name: str) -> bool:
    """
    Use DeepSeek API to determine if a company is a publicly traded stock.
    Returns True if it's a stock, False otherwise.
    """
    if active_provider() is None:
        logger.debug("DeepSeek API key not configured, skipping classification")
        return True  # fallback: assume it's a stock
    
    prompt = f"Is '{company_name}' a singular publicly traded company (stock) that can be analyzed as an investment? Answer only YES or NO."
    response = call_deepseek(prompt)
    if response:
        return response.strip().upper() == 'YES'
    return True  # fallback

def extract_ticker(company_name: str) -> Optional[str]:
    """
    Use DeepSeek API to extract ticker symbol for a company.
    Returns ticker symbol or None.
    """
    if active_provider() is None:
        logger.debug("DeepSeek API key not configured, skipping ticker extraction")
        return None
    
    prompt = f"What is the stock ticker for '{company_name}'? Respond only with the ticker symbol or 'NOT_A_STOCK' if it's not a publicly traded company."
    response = call_deepseek(prompt)
    if response:
        logger.info(f"DeepSeek response for '{company_name}': {response}")
        if response.strip().upper() != 'NOT_A_STOCK':
            ticker = response.strip().upper()
            logger.info(f"DeepSeck extracted ticker {ticker} for {company_name}")
            return ticker
    logger.info(f"DeepSeek could not extract ticker for {company_name}")
    return None

def call_deepseek(prompt: str, max_tokens: int = 10) -> Optional[str]:
    """Complete a short ticker request with the active provider."""
    return complete(
        [{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        temperature=0.0,
        timeout=30,
    )

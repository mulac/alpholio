import logging

from alpholio.portfolio.management import Portfolio
from alpholio.custodians.trading212 import Trading212
from alpholio.config import settings


def main():
    """Main entry point for the Alpholio application."""
    logging.basicConfig(
        level=logging.DEBUG, format="%(asctime)s - %(levelname)s - %(message)s"
    )

    # Instantiate the Trading212 custodian connector with the API key from settings.
    trading212_isa = Trading212("ISA", api_key=settings.TRADING212_ISA_API_KEY)
    trading212_invest = Trading212(
        "Invest",
        api_key=settings.TRADING212_INVEST_API_KEY,
        secret_key=settings.TRADING212_INVEST_SECRET_KEY,
    )

    # Create a portfolio and add the custodian.
    my_portfolio = Portfolio()
    my_portfolio.add_custodian(trading212_isa)
    my_portfolio.add_custodian(trading212_invest)

    # Sync trades and calculate holdings.
    my_portfolio.sync_data()
    my_portfolio.process()

    # Display the portfolio.
    my_portfolio.display()


if __name__ == "__main__":
    main()

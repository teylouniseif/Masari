from setuptools import setup, find_packages

setup(
    name="flouss",
    version="0.1.0",
    author="Saif Kurdi-Teylouni",
    author_email="teylouniseif@gmail.com",
    description="A trading bot",
    long_description=open("README.md").read(),
    long_description_content_type="text/markdown",
    url="https://github.com/teylouniseif/flouss",
    packages=find_packages(),
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
    ],
    python_requires=">=3.10",
    install_requires=[
        # "binance" (the ccxt-based package) was listed next to python-binance;
        # both install a top-level binance/ package and overwrite each other.
        "alpaca-trade-api",
        "web3",
        "eth-account",
        "openai",
        "python-dotenv",
        "requests",
        "pandas",
        "numpy",
        "pytest-asyncio",
        "langchain",
        "langchain-community",
        "langchain-core",
        "langchain-openai",
        "langchain-text-splitters",
        "autopep8",
        "pytest",
        "pre-commit",
        "python-binance",
        "yfinance",
        # pandas.read_html, used by the S&P 500 scraper (StockScreener).
        "lxml",
    ],
)

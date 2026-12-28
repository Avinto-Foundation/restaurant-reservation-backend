from .esewa import EsewaProvider
from .stripe import StripeProvider

# In the order in which guests see them.
PROVIDERS = {
    provider.name: provider for provider in (EsewaProvider(), StripeProvider())
}


def get_provider(name):
    return PROVIDERS[name]


def providers_for(currency):
    return [
        provider
        for provider in PROVIDERS.values()
        if currency in provider.currencies and provider.is_ready()
    ]

"""Private adapters of the pretend world, registered the way the app's own guide describes."""
from simulation import adapters, world


def register(app, settings):
    adapters.register(app, world.CURRENT)

"""
consoleLogger
format=%(asctime)s [%(levelname)s] %(name)s : %(message)s
Event message   ::= <Datetime> [<LogLevel>] <Message>
Datetime        ::= <Date and Time in UTC>
LogLevel        ::= DEBUG | INFO | WARNING | ERROR | CRITICAL
Message         ::= <CodeLocation>: <string>

metricsLogger
Event message   ::= <Datetime> <Preamble> <Identifier> <Event details>
Datetime        ::= <Date and Time in UTC>

Preamble        ::= User event | Project event | Publication event

Identifier      ::= <User> | <Project> | <Publication>
User            ::= usr:<UUID>[:<User email>]
Project         ::= prj:<UUID>
Publication     ::= pub:<UUID>

Event details   ::= <Verb> [ <Attribute name> <Attribute value>] [by <User>]
Verb            ::= create | modify-add | modify-remove | delete
Attribute name  ::= <string>
Attribute value ::= <string>
UUID            ::= <uuid string>
"""

import logging.config
import os
import time

logging.Formatter.converter = time.gmtime
logging.config.fileConfig(os.path.dirname(os.path.abspath(__file__)) + '/logging.ini')

# Connexion's request decorators log the full request URL -- query string
# included, so `?secret=` on /bastionkeys -- at DEBUG, and at ERROR on a
# schema failure. logging.ini sends the root logger to the console at DEBUG.
# They were silent only because fileConfig disables the loggers that already
# exist, and the served app happens to import connexion first; any process
# that imports this module first had them live. Make the silence explicit,
# so it holds in either order: every connexion.* logger inherits this level.
logging.getLogger('connexion').setLevel(logging.CRITICAL)

# create logger
consoleLogger = logging.getLogger('consoleLogger')
metricsLogger = logging.getLogger('metricsLogger')

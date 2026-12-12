"""Zip root shim for direct code deploy.

``scripts/deploy_agentcore.py`` copies this file to ``main.py`` at the root
of the deployment zip. AgentCore then imports the package beside it.
"""

from agent.main import main

if __name__ == "__main__":
    main()

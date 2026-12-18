API reference
=============

Client
------

.. autoclass:: pyesios.EsiosClient
   :members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_header, key_required,
      missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent, announce_each_attempt, default_connect_timeout,
      session_user_agent, live_retry_policy, give_up_on_last

Exceptions
----------

.. autoexception:: pyesios.EsiosError
   :show-inheritance:

.. autoexception:: pyesios.EsiosAuthError
   :show-inheritance:

.. autoexception:: pyesios.EsiosHTTPError
   :show-inheritance:

Command line
------------

.. autofunction:: pyesios.main

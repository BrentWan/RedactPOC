import json
import unittest

import azure.functions as func

from function_app import app, status


class StatusTests(unittest.TestCase):
    def test_status_is_only_a_deployment_check(self):
        request = func.HttpRequest(method="GET", url="/api/status", body=b"")
        response = status(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()),
                         {"service": "RedactIT", "processing": "disabled"})

    def test_status_is_key_protected_and_timer_does_not_run_on_startup(self):
        functions = app.get_functions()
        self.assertEqual(len(functions), 3)
        bindings = [json.loads(function.get_function_json())["bindings"][0] for function in functions]
        http = next(binding for binding in bindings if binding["type"] == "httpTrigger"
                    and binding["route"] == "status")
        diagnostic = next(binding for binding in bindings if binding["type"] == "httpTrigger"
                          and binding["route"] == "diagnostics")
        timer = next(binding for binding in bindings if binding["type"] == "timerTrigger")
        self.assertEqual(http["route"], "status")
        self.assertEqual(http["authLevel"].casefold(), "function")
        self.assertEqual(http["methods"], ["GET"])
        self.assertEqual(diagnostic["authLevel"].casefold(), "function")
        self.assertEqual(diagnostic["methods"], ["GET"])
        self.assertFalse(timer["runOnStartup"])


if __name__ == "__main__":
    unittest.main()

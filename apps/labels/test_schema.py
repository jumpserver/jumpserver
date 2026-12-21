import json
from unittest.mock import patch

import yaml
from django.test import override_settings
from django.urls import include, path
from rest_framework.test import APITestCase

from jumpserver.views.swagger import JsonApi, YamlApi
from users.models import User


@override_settings(
    MIDDLEWARE=[],
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
)
class LabelBindingSchemaTests(APITestCase):
    resources = '/api/v1/labels/labels/{label}/resource-types/{res_type}/resources/'
    bindings = '/api/v1/labels/labeled-resources/'

    def setUp(self) -> None:
        patterns = [path('api/v1/labels/', include('labels.urls'))]
        for view in (JsonApi, YamlApi):
            self.enterContext(patch.object(view, 'patterns', patterns))
        self.client.force_authenticate(User(username='swagger'))
        response = self.client.get('/api/swagger.json')
        self.assertEqual(response.status_code, 200, response.content)
        self.schema = json.loads(response.content)

    def test_swagger_ui_and_json_export_publish_the_same_binding_operations(self) -> None:
        paths = self.schema['paths']
        response = self.client.get('/api/swagger.yaml')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(paths, yaml.safe_load(response.content)['paths'])
        self.assertEqual(set(paths[self.resources]), {'get', 'put'})
        self.assertEqual(set(paths[self.resources + '{id}/']), {'get', 'delete'})
        self.assertEqual(set(paths[self.bindings]), {'get'})
        self.assertEqual(set(paths[self.bindings + '{id}/']), {'get', 'patch', 'delete'})

    def test_replace_parameters_body_and_examples(self) -> None:
        operation = self.schema['paths'][self.resources]['put']
        params = {param['name']: param for param in operation['parameters']}
        self.assertEqual(set(params), {'label', 'res_type'})
        for param in params.values():
            self.assertEqual(param['in'], 'path')
            self.assertTrue(param['required'])
        self.assertEqual(params['label']['schema']['format'], 'uuid')
        self.assertEqual(params['res_type']['schema']['type'], 'integer')

        components = self.schema['components']['schemas']
        self.assertTrue(operation['requestBody']['required'])
        request = operation['requestBody']['content']['application/json']
        body = components[request['schema']['$ref'].split('/')[-1]]
        self.assertEqual(body['required'], ['res_ids'])
        ids = body['properties']['res_ids']
        self.assertEqual(ids['type'], 'array')
        self.assertEqual(ids['items']['type'], 'string')
        self.assertEqual(ids.get('minItems', 0), 0)
        examples = [example['value']['res_ids'] for example in request['examples'].values()]
        self.assertIn([], examples)
        self.assertTrue(any(examples))

        self.assertIn('400', operation['responses'])
        response = operation['responses']['200']['content']['application/json']
        result = components[response['schema']['$ref'].split('/')[-1]]
        self.assertEqual(result['properties']['total']['type'], 'integer')
        self.assertIn({'total': 1}, [example['value'] for example in response['examples'].values()])

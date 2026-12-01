// Doc lint for the map's own code: every export is documented (TSDoc) and declares its
// return type. The build scripts come from the wc3-ts template and the map's globals
// declaration is generated, so both are left out; type checking stays with `tsc`.
import jsdoc from 'eslint-plugin-jsdoc';
import tseslint from 'typescript-eslint';

const code = ['src/**/*.ts'];

export default [
  { ignores: ['dist/**', 'node_modules/**', 'maps/**', 'scripts/**', 'src/war3map.d.ts'] },
  { files: code, ...jsdoc.configs['flat/recommended-tsdoc-error'] },
  {
    files: code,
    languageOptions: { parser: tseslint.parser },
    plugins: { '@typescript-eslint': tseslint.plugin },
    rules: {
      'jsdoc/require-jsdoc': [
        'error',
        {
          publicOnly: true,
          require: {
            FunctionDeclaration: true,
            ClassDeclaration: true,
            MethodDefinition: true,
            ArrowFunctionExpression: true,
          },
          contexts: ['TSInterfaceDeclaration', 'TSTypeAliasDeclaration', 'TSEnumDeclaration'],
        },
      ],
      '@typescript-eslint/explicit-module-boundary-types': 'error',
      // One blank line between the description and the first tag, as TSDoc writes it.
      'jsdoc/tag-lines': ['error', 'any', { startLines: 1 }],
      // TSDoc has no syntax for a destructured parameter's members.
      'jsdoc/require-param': ['error', { checkDestructured: false, checkDestructuredRoots: false }],
      'jsdoc/check-param-names': ['error', { checkDestructured: false }],
    },
  },
];

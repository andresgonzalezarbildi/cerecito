"""Compatibilidad: el instalador acumulativo fue reemplazado por el parche puntual."""
import sys
from recuperar_cerecito import main

if __name__ == '__main__':
    sys.argv.append('--solo-parche')
    sys.exit(main())

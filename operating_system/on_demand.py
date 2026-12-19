"""Without socket activation the browser starts its own service on demand."""


def install(paths, command, write_whole):
    return False, "This computer starts ZERO's HTTP door when you open zero web."


def uninstall(paths):
    return True, "The HTTP door starts on demand."


def handed_socket():
    return None


def held(paths):
    return False


def clean_address_installed(paths, command):
    return False


def export_clean_address(paths, command, write_whole, folder):
    raise ValueError("This service manager does not support exporting socket units.")

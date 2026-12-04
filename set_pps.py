import os 
import subprocess
import time
def run_command(command):
    try:
        result = subprocess.run(
            command,
            check=True             # raises CalledProcessError if exit code != 0
        )
        return 0
    except subprocess.CalledProcessError as e:
        print("Script failed with exit code:", e.returncode)
        print("Error output:", e.stderr)
        return 1

def set_pps():
    """
    Script to set PPS in remote dg645 device through ethernet.
    
    """
    dg645_ip = "129.82.140.137"
    dg_heartbeat_file = 'dg_heartbeat.txt'
    with open(dg_heartbeat_file, "w") as file:
        file.write("False")
    print('Waiting to turn on PPS...')
    while True:
        content = 0
        if not os.path.exists(dg_heartbeat_file):
            time.sleep(0.5)
            continue

        with open(dg_heartbeat_file, "r") as file:
            content = file.read().strip()
            if content == '':
                continue
        if content == "True":
            dg_command = ["./dg_ctrl_pps", dg645_ip, "0"]
            command_failed = run_command(dg_command)
            if command_failed:
                print('WARNING: PPS command failed (1).')
            else:
                print('PPS turned off to prepare for new run, waiting set amount of time before enabling PPS.')
            time.sleep(45)
            dg_command = ["./dg_ctrl_pps", dg645_ip, "1"]
            command_failed = run_command(dg_command)
            if command_failed:
                print('WARNING: PPS command failed (2).')
            else:
                print('PPS turned on.')
            with open(dg_heartbeat_file, "w") as file:
                file.write("False")
        elif content == "False":
            continue
        else:
            print(f'Failed to read text file, or invalid value found in heartbeat file ({content=}).')
            continue 


                

if __name__ == "__main__":
    set_pps()
